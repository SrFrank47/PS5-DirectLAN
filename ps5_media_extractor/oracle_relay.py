#!/usr/bin/env python3
"""
Local TCP relay (32 bytes in -> 40 bytes out) for PS5 Data Transfer PPR key derivation.
Compatible with:
  1) GarlicSaves remote oracle (no-JB mode, replicating src-tauri/core/src/oracle.rs & http.rs)
  2) Local LAN oracle (e.g. jailbroken PS5 running ncdt_oracle_server.elf on port 9022)

GPL-3.0-or-later
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

DEFAULT_SERVER_URL = "https://garlicsaves.com"
USER_AGENT = "GarlicTransfer"


@dataclass
class OracleConfig:
    use_remote: bool = True
    server_url: str = DEFAULT_SERVER_URL
    worker_key: str = ""
    proxy_url: str = ""
    local_host: str = "192.168.0.125"
    local_port: int = 9022
    wait_seconds: int = 600


def _parse_headerless_ini(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith((";", "#", "[")):
            continue
        if "=" in line:
            key, val = line.split("=", 1)
            values[key.strip()] = val.strip()
    return values


def load_oracle_config(
    config_path: Optional[Path] = None,
    *,
    worker_key: Optional[str] = None,
    server_url: Optional[str] = None,
    proxy_url: Optional[str] = None,
    local_host: Optional[str] = None,
    local_port: Optional[int] = None,
    force_local: bool = False,
) -> OracleConfig:
    cfg = OracleConfig()

    if config_path is not None:
        path = Path(config_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Archivo de configuración no encontrado: {path}")

        if path.suffix.lower() == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
            gs = data.get("garlicSaves", data)
            if isinstance(gs, dict):
                cfg.worker_key = str(
                    gs.get("workerKey") or gs.get("worker_key") or ""
                ).strip()
                if gs.get("serverUrl"):
                    cfg.server_url = str(gs["serverUrl"]).strip()
                if gs.get("proxyUrl"):
                    cfg.proxy_url = str(gs["proxyUrl"]).strip()
            cfg.use_remote = True
        else:
            ini = _parse_headerless_ini(path)
            cfg.use_remote = ini.get("useRemoteOracle", "true").lower() not in (
                "0",
                "false",
                "no",
            )
            cfg.server_url = ini.get("serverUrl") or DEFAULT_SERVER_URL
            cfg.worker_key = ini.get("workerKey", "")
            cfg.proxy_url = ini.get("proxyUrl", "")
            cfg.local_host = ini.get("oracleHost") or cfg.local_host
            if ini.get("oraclePort"):
                cfg.local_port = int(ini["oraclePort"])

    if force_local:
        cfg.use_remote = False
    if worker_key:
        cfg.worker_key = worker_key.strip()
    if server_url:
        cfg.server_url = server_url.strip()
    if proxy_url is not None:
        cfg.proxy_url = proxy_url.strip()
    if local_host:
        cfg.local_host = local_host.strip()
    if local_port:
        cfg.local_port = int(local_port)

    if cfg.use_remote and not cfg.worker_key:
        raise ValueError(
            "Modo sin JB requiere workerKey (pásalo mediante --config config.json / config.ini o --worker-key)."
        )
    return cfg


def _build_multipart_form(fields: list[tuple[str, str]]) -> tuple[str, bytes]:
    boundary = f"----GarlicTransfer{uuid.uuid4().hex}"
    chunks: list[str] = []
    for name, value in fields:
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n"
        )
    chunks.append(f"--{boundary}--\r\n")
    content_type = f"multipart/form-data; boundary={boundary}"
    return content_type, "".join(chunks).encode("utf-8")


def _recv_exact_sock(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise EOFError(f"Socket cerrado tras {len(buf)}/{size} bytes")
        buf.extend(chunk)
    return bytes(buf)


class GarlicOracleRelay:
    """
    Context-managed local TCP relay (127.0.0.1:<ephemeral>) compatible with
    poc.dt_ppr_client.derive_with_oracle().
    If cfg.use_remote is False, exposes (cfg.local_host, cfg.local_port) directly.
    """

    def __init__(self, cfg: OracleConfig, log: Optional[Callable[[str], None]] = None):
        self.cfg = cfg
        self.log = log or (lambda msg: print(msg, flush=True))
        self._server_sock: Optional[socket.socket] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.host: str = cfg.local_host
        self.port: int = cfg.local_port
        self.last_error: str = ""

        if cfg.proxy_url:
            proxy = (
                cfg.proxy_url if "://" in cfg.proxy_url else f"http://{cfg.proxy_url}"
            )
            handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            self._opener = urllib.request.build_opener(handler)
        else:
            self._opener = urllib.request.build_opener()

    def __enter__(self) -> "GarlicOracleRelay":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    def start(self) -> tuple[str, int]:
        if not self.cfg.use_remote:
            self.host = self.cfg.local_host
            self.port = self.cfg.local_port
            self.log(f"[oracle] Usando oráculo local en LAN: {self.host}:{self.port}")
            return self.host, self.port

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        srv.settimeout(0.25)
        self._server_sock = srv
        self.host, self.port = srv.getsockname()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._accept_loop, name="garlic-oracle-relay", daemon=True
        )
        self._thread.start()
        self.log(f"[oracle] Relay remoto GarlicSaves activo en {self.host}:{self.port}")
        return self.host, self.port

    def stop(self) -> None:
        self._stop.set()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _accept_loop(self) -> None:
        assert self._server_sock is not None
        while not self._stop.is_set():
            try:
                client, _ = self._server_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_client, args=(client,), daemon=True
            ).start()

    def _handle_client(self, sock: socket.socket) -> None:
        with sock:
            sock.settimeout(10.0)
            try:
                raw = _recv_exact_sock(sock, 32)
            except (EOFError, OSError):
                return
            client_hex = raw[:16].hex()
            server_hex = raw[16:32].hex()
            try:
                keys = self._derive_remote(client_hex, server_hex)
                sock.sendall(keys)
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                self.log(f"[oracle] Error derivando llaves: {exc}")

    def _http_json(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: Optional[bytes] = None,
        timeout: int = 30,
        retry_statuses: tuple[int, ...] = (429, 500, 502, 503, 504),
        max_attempts: int = 3,
    ) -> tuple[int, dict, int]:
        url = f"{self.cfg.server_url.rstrip('/')}/api/v1/jobs{path}"
        all_headers = {"User-Agent": USER_AGENT, **headers}

        for attempt in range(1, max_attempts + 1):
            if self._stop.is_set():
                raise RuntimeError("Relay detenido")
            req = urllib.request.Request(
                url, data=body, headers=all_headers, method=method
            )
            status = 0
            retry_after = 0
            raw_text = ""
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    status = resp.status
                    retry_after = int(resp.headers.get("Retry-After", "0") or 0)
                    raw_text = resp.read(16 * 1024 * 1024).decode(
                        "utf-8", errors="replace"
                    )
            except urllib.error.HTTPError as err:
                status = err.code
                retry_after = (
                    int(err.headers.get("Retry-After", "0") or 0) if err.headers else 0
                )
                raw_text = err.read(16 * 1024 * 1024).decode("utf-8", errors="replace")
            except (urllib.error.URLError, TimeoutError, OSError) as err:
                if attempt >= max_attempts:
                    raise RuntimeError(
                        f"Error de red contactando GarlicSaves: {err}"
                    ) from err
                pause = min(15, 1 << (attempt - 1))
                self.log(f"[oracle] Error de red ({err}); reintentando en {pause}s...")
                self._stop.wait(pause)
                continue

            try:
                parsed = json.loads(raw_text) if raw_text else {}
            except ValueError:
                parsed = {
                    "error": f"Respuesta no JSON (HTTP {status}): {raw_text[:200]}"
                }

            if status in retry_statuses and attempt < max_attempts:
                err_msg = str(parsed.get("error", "")).lower()
                if "daily" not in err_msg and "suspend" not in err_msg:
                    pause = min(15, 1 << (attempt - 1))
                    self.log(
                        f"[oracle] HTTP {status}; reintentando en {pause}s ({attempt}/{max_attempts - 1})..."
                    )
                    self._stop.wait(pause)
                    continue
            return status, parsed, retry_after

        raise RuntimeError("Se agotaron los reintentos contra GarlicSaves")

    def _derive_remote(self, client_hex: str, server_hex: str) -> bytes:
        deadline = time.monotonic() + self.cfg.wait_seconds
        idempotency_key = str(uuid.uuid4())

        # 1. Enviar trabajo ppr_derive (multipart/form-data)
        job_id = ""
        job_token = ""
        while True:
            if time.monotonic() >= deadline or self._stop.is_set():
                raise TimeoutError("Tiempo agotado enviando ppr_derive a GarlicSaves")
            content_type, payload = _build_multipart_form(
                [
                    ("operation", "ppr_derive"),
                    ("client_value", client_hex),
                    ("server_value", server_hex),
                ]
            )
            status, data, retry_after = self._http_json(
                "POST",
                "",
                headers={
                    "Content-Type": content_type,
                    "X-Worker-Key": self.cfg.worker_key,
                    "Idempotency-Key": idempotency_key,
                },
                body=payload,
                timeout=60,
                retry_statuses=(429, 502, 503, 504),
                max_attempts=3,
            )
            if 200 <= status < 300:
                job_id = str(data.get("job_id") or "")
                job_token = str(data.get("job_token") or "")
                if not job_id:
                    raise RuntimeError("GarlicSaves no devolvió job_id")
                break

            err_msg = str(data.get("error") or f"HTTP {status}")
            lower = err_msg.lower()
            is_busy = status in (429, 503) or any(
                w in lower for w in ("queue", "closed", "busy", "too many")
            )
            if not is_busy or "daily" in lower or "suspend" in lower:
                raise RuntimeError(
                    f"GarlicSaves rechazó ppr_derive ({status}): {err_msg}"
                )
            pause = max(5, min(120, retry_after)) if retry_after > 0 else 30
            self.log(f"[oracle] Cola ocupada ({err_msg}). Reintentando en {pause}s...")
            self._stop.wait(pause)

        self.log(f"[oracle] Trabajo ppr_derive enviado: {job_id}")

        # 2. Polling de estado
        auth_headers = {
            "X-Worker-Key": self.cfg.worker_key,
            "X-Job-Token": job_token,
        }
        seen_logs = 0
        last_pos = 0
        last_note = time.monotonic()

        while True:
            if time.monotonic() >= deadline or self._stop.is_set():
                raise TimeoutError("Tiempo agotado esperando derivación en GarlicSaves")
            status, data, _ = self._http_json(
                "GET", f"/{job_id}", headers=auth_headers, timeout=30, max_attempts=5
            )
            if not (200 <= status < 300):
                raise RuntimeError(
                    f"No se pudo consultar el trabajo ({status}): {data.get('error', '')}"
                )

            logs = data.get("logs") or []
            if isinstance(logs, list):
                for entry in logs[seen_logs:]:
                    if isinstance(entry, dict) and entry.get("msg"):
                        self.log(f"[worker] {entry['msg']}")
                        last_note = time.monotonic()
                seen_logs = len(logs)

            job_status = str(data.get("status") or "")
            pos = int(data.get("queue_position") or 0)
            total = data.get("queue_total") or ""
            if job_status == "queued" and pos > 0 and pos != last_pos:
                last_pos = pos
                last_note = time.monotonic()
                self.log(
                    f"[oracle] En cola: posición {pos}" + (f"/{total}" if total else "")
                )

            if job_status == "done":
                break
            if job_status == "failed":
                raise RuntimeError(
                    f"El worker falló: {data.get('error', 'sin detalle')}"
                )

            if time.monotonic() - last_note >= 30:
                last_note = time.monotonic()
                self.log(
                    f"[oracle] Esperando a GarlicSaves ({job_status or 'unknown'})..."
                )
            self._stop.wait(1.0)

        # 3. Obtener las 40 bytes de llaves (key1 + key2 + nonce1 + nonce2)
        status, data, _ = self._http_json(
            "GET", f"/{job_id}/result", headers=auth_headers, timeout=30, max_attempts=3
        )
        if not (200 <= status < 300):
            raise RuntimeError(
                f"No se pudo obtener el resultado ({status}): {data.get('error', '')}"
            )

        out = bytearray()
        for field, expected_len in (
            ("key1", 16),
            ("key2", 16),
            ("nonce1", 4),
            ("nonce2", 4),
        ):
            hex_val = data.get(field)
            if not isinstance(hex_val, str):
                raise RuntimeError(f"Resultado del worker sin campo {field}")
            raw_part = bytes.fromhex(hex_val)
            if len(raw_part) != expected_len:
                raise RuntimeError(f"Longitud inválida para {field}: {len(raw_part)}")
            out.extend(raw_part)
        return bytes(out)
