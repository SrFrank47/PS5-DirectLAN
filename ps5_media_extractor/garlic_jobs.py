#!/usr/bin/env python3
"""
Fase A2: Laboratorio de Partidas con GarlicSaves (Decrypt, Encrypt y Resign).

Protocolo verificado en GarlicTransfer (hosted.rs y dt_resign.py):
  - Transporte mediante curl (compatible con Cloudflare en Windows 10/11).
  - <= 10 MiB: POST /api/v1/jobs multipart directo ('files').
  - >  10 MiB: POST /api/upload/init -> /api/upload/{id}/chunk/{i} -> /complete -> /api/v1/jobs ('upload_ids').
  - Seguimiento: GET /api/v1/jobs/{job_id} (con X-Worker-Key y X-Job-Token).
  - Descarga:    GET /api/v1/jobs/{job_id}/result.
  - account_id:  convertido a orden little-endian de param.sfo.

GPL-3.0-or-later
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, Optional

from .garlic_client import (
    MSG_DAILY_LIMIT,
    MSG_SUSPENDED,
    is_daily_limit_error,
    is_suspended_error,
)
from .media_transfer import GFP5_HEADER_SIZE, GFP5_MAGIC, sanitize_windows_component
from .oracle_relay import DEFAULT_SERVER_URL
from .save_backup import (
    BACKUP_FORMAT_VERSION,
    BACKUP_MANIFEST_NAME,
    HISTORY_DIR_NAME,
    _archive_existing_backup,
)
from .save_restore import (
    ConsoleSnapshot,
    LocalSaveBackup,
    discover_local_backups,
    load_console_snapshots,
)

CHUNK_SIZE = 10 * 1024 * 1024  # 10 MiB (CHUNK en hosted.rs)
MIB = 1024 * 1024
LAB_DIR_NAME = "_Lab"
LAB_META_NAME = ".lab_meta.json"
ACCOUNT_HEX_RE = re.compile(r"^[0-9a-fA-F]{16}$")

CURL_BIN = shutil.which("curl.exe") or shutil.which("curl") or "curl"


class GarlicJobError(RuntimeError):
    pass


class GarlicJobCancelled(GarlicJobError):
    pass


@dataclass
class JobProgress:
    phase: str  # 'upload' | 'queued' | 'running' | 'download' | 'apply' | 'done'
    percent: float
    detail: str
    job_id: str = ""
    queue_position: Optional[int] = None
    queue_total: Optional[int] = None


@dataclass
class LabWorkspace:
    workspace_dir: Path
    files_dir: Path
    meta_path: Path
    meta: dict


# ---------------------------------------------------------------------------
# Utilidades de protocolo y formatos PS5 / PS4
# ---------------------------------------------------------------------------


def sfo_account_id(account_hex_be: str) -> str:
    """Convierte Account ID 16-hex (big-endian) al orden little-endian de param.sfo."""
    clean = (account_hex_be or "").strip()
    if not ACCOUNT_HEX_RE.fullmatch(clean) or int(clean, 16) == 0:
        raise GarlicJobError(
            "El PSN Account ID debe tener 16 dígitos hexadecimales válidos (no cero)."
        )
    return bytes.fromhex(clean)[::-1].hex()


def _parse_too_large(message: str) -> Optional[str]:
    m = re.search(
        r"File too large:\s*(.+?)\s+is\s+(\d+)\s*MB,\s*max is\s*(\d+)",
        message or "",
        re.IGNORECASE,
    )
    if not m:
        return None
    name, size_mb, max_mb = m.group(1).strip(), m.group(2), m.group(3)
    return (
        f"GarlicSaves rechazó '{name}': pesa {size_mb} MB y el límite actual por archivo es {max_mb} MB. "
        "No se modificó ningún archivo local."
    )


def _format_refusal(status: int, raw_text: str) -> GarlicJobError:
    msg = ""
    try:
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict) and parsed.get("error"):
            msg = str(parsed["error"])
    except ValueError:
        pass
    if not msg:
        msg = re.sub(r"<[^>]+>", " ", raw_text or "")
        msg = re.sub(r"\s+", " ", msg).strip()[:300]

    too_big = _parse_too_large(msg)
    if too_big:
        return GarlicJobError(too_big)
    if is_daily_limit_error(msg):
        return GarlicJobError(MSG_DAILY_LIMIT)
    if is_suspended_error(msg):
        return GarlicJobError(MSG_SUSPENDED)
    return GarlicJobError(
        f"GarlicSaves respondió HTTP {status}: {msg or 'error sin detalle'}"
    )


def _check_cancel(cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise GarlicJobCancelled("Operación cancelada por el usuario.")


def _sleep_cancellable(seconds: float, cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is None:
        time.sleep(seconds)
        return
    if cancel_event.wait(timeout=max(0.0, seconds)):
        raise GarlicJobCancelled("Operación cancelada por el usuario.")


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _build_gfp5_file_header(
    entry_id: int, ps5_path: str, size: int, mtime: Optional[float] = None
) -> str:
    encoded = ps5_path.encode("utf-8")
    if len(encoded) >= 1024:
        raise GarlicJobError(f"Ruta PS5 demasiado larga: {ps5_path}")
    now = int(time.time())
    mod = int(mtime) if (mtime and 0 < int(mtime) <= now + 86400) else now
    hdr = bytearray(GFP5_HEADER_SIZE)
    struct.pack_into("<II", hdr, 0, GFP5_MAGIC, entry_id)
    struct.pack_into("<Q", hdr, 0x20, size)
    struct.pack_into("<Q", hdr, 0xC0, now)
    struct.pack_into("<Q", hdr, 0xD0, mod)
    struct.pack_into("<Q", hdr, 0xE0, now)
    struct.pack_into("<Q", hdr, 0xF0, size)
    struct.pack_into("<Q", hdr, 0xF8, mod)
    struct.pack_into("<H", hdr, 0x110, 0x8180)
    hdr[276 : 276 + len(encoded)] = encoded
    return hdr.hex()


def _build_gfp5_final_header(entry_id: int) -> str:
    hdr = bytearray(GFP5_HEADER_SIZE)
    struct.pack_into("<II", hdr, 0, GFP5_MAGIC, entry_id)
    hdr[274] = 1
    return hdr.hex()


def group_backup_slots(backup: LocalSaveBackup) -> list[dict]:
    """
    Agrupa los archivos de un LocalSaveBackup en slots enviables a GarlicSaves:
      - PS5: cada archivo cifrado es 1 slot independiente.
      - PS4: cada imagen se empareja con su archivo compañero '<nombre>.bin'.
    """
    file_entries = []
    for item in backup.files:
        rel = str(item.get("relative_file") or item.get("file") or "")
        fpath = (backup.backup_dir / Path(rel)).resolve()
        file_entries.append((item, rel, fpath))

    if backup.save_type != "savedata":
        slots = []
        for item, rel, fpath in file_entries:
            name = PurePosixPath(rel).name
            slots.append(
                {
                    "slot_name": name,
                    "files": [fpath],
                    "items": [item],
                    "size": int(item.get("size", 0)),
                }
            )
        return slots

    # PS4: emparejar imagen + .bin
    by_lower: dict[str, tuple[dict, str, Path]] = {
        rel.casefold(): (item, rel, fpath) for item, rel, fpath in file_entries
    }
    used: set[str] = set()
    slots = []
    for item, rel, fpath in file_entries:
        key = rel.casefold()
        if key in used or key.endswith(".bin"):
            continue
        bin_key = (rel + ".bin").casefold()
        pair = by_lower.get(bin_key)
        used.add(key)
        if pair is not None:
            used.add(bin_key)
            slots.append(
                {
                    "slot_name": PurePosixPath(rel).name,
                    "files": [fpath, pair[2]],
                    "items": [item, pair[0]],
                    "size": int(item.get("size", 0)) + int(pair[0].get("size", 0)),
                }
            )
        else:
            slots.append(
                {
                    "slot_name": PurePosixPath(rel).name,
                    "files": [fpath],
                    "items": [item],
                    "size": int(item.get("size", 0)),
                }
            )

    # Cualquier .bin suelto (raro)
    for item, rel, fpath in file_entries:
        key = rel.casefold()
        if key not in used:
            slots.append(
                {
                    "slot_name": PurePosixPath(rel).name,
                    "files": [fpath],
                    "items": [item],
                    "size": int(item.get("size", 0)),
                }
            )
    return slots


# ---------------------------------------------------------------------------
# Cliente HTTP basado en curl (sin bloqueo Cloudflare, soporta cancelación)
# ---------------------------------------------------------------------------


class GarlicJobsClient:
    def __init__(
        self,
        *,
        server_url: str = DEFAULT_SERVER_URL,
        worker_key: str = "",
        installation_id: str = "",
        proxy_url: str = "",
    ) -> None:
        origin = (server_url or DEFAULT_SERVER_URL).strip().rstrip("/")
        if not origin.lower().startswith(("http://", "https://")):
            raise GarlicJobError("Configura una URL válida de GarlicSaves en Ajustes.")
        if not (worker_key or "").strip():
            raise GarlicJobError(
                "Inicia sesión en GarlicSaves antes de usar el Laboratorio de Partidas."
            )
        self.origin = origin
        self.worker_key = worker_key.strip()
        self.installation_id = (installation_id or "").strip()
        self.proxy_url = (proxy_url or "").strip()

    def _run_curl(
        self,
        args: list[str],
        *,
        timeout: int = 300,
        cancel_event: Optional[threading.Event] = None,
        output_file: Optional[Path] = None,
    ) -> tuple[int, dict[str, str], bytes]:
        _check_cancel(cancel_event)
        with tempfile.TemporaryDirectory(prefix="ps5_curl_") as tmp:
            hdr_path = Path(tmp) / "headers.txt"
            body_path = (
                output_file if output_file is not None else (Path(tmp) / "body.bin")
            )

            cmd = [
                CURL_BIN,
                "-sS",
                "--connect-timeout",
                "20",
                "--max-time",
                str(timeout),
                "-D",
                hdr_path.as_posix(),
                "-o",
                body_path.as_posix(),
                "-w",
                "%{http_code}",
                "-H",
                f"X-Worker-Key: {self.worker_key}",
            ]
            if self.installation_id:
                cmd.extend(["-H", f"X-Installation-Id: {self.installation_id}"])
            if self.proxy_url:
                proxy = (
                    self.proxy_url
                    if "://" in self.proxy_url
                    else f"http://{self.proxy_url}"
                )
                cmd.extend(["--proxy", proxy])
            cmd.extend(args)

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                while proc.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        proc.terminate()
                        try:
                            proc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        raise GarlicJobCancelled("Operación cancelada por el usuario.")
                    time.sleep(0.15)
                stdout_b, stderr_b = proc.communicate()
            except BaseException:
                if proc.poll() is None:
                    proc.kill()
                raise

            if proc.returncode != 0:
                err_txt = stderr_b.decode("utf-8", errors="replace").strip()
                raise GarlicJobError(
                    f"Error de red (curl {proc.returncode}): {err_txt}"
                )

            status_str = stdout_b.decode("ascii", errors="replace").strip()
            status = int(status_str) if status_str.isdigit() else 0

            headers: dict[str, str] = {}
            if hdr_path.is_file():
                for line in hdr_path.read_text(
                    encoding="latin-1", errors="replace"
                ).splitlines():
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()

            body = (
                b""
                if output_file is not None
                else (body_path.read_bytes() if body_path.is_file() else b"")
            )
            return status, headers, body

    def _upload_chunked_file(
        self,
        file_path: Path,
        *,
        on_chunk_sent: Callable[[int], None],
        cancel_event: Optional[threading.Event],
    ) -> str:
        safe_name = re.sub(r'["\r\n]', "_", file_path.name)
        size = file_path.stat().st_size
        init_payload = json.dumps(
            {
                "filename": safe_name,
                "total_size": size,
                "chunk_size": CHUNK_SIZE,
            }
        )

        status, _, body = self._run_curl(
            [
                "-X",
                "POST",
                "-H",
                "Content-Type: application/json",
                "--data-raw",
                init_payload,
                f"{self.origin}/api/upload/init",
            ],
            timeout=60,
            cancel_event=cancel_event,
        )
        if not (200 <= status < 300):
            raise _format_refusal(status, body.decode("utf-8", errors="replace"))
        created = json.loads(body.decode("utf-8", errors="replace"))
        upload_id = str(created.get("upload_id") or "")
        if not upload_id:
            raise GarlicJobError(
                "GarlicSaves no devolvió upload_id al iniciar subida por bloques."
            )

        total_chunks = max(1, math.ceil(size / CHUNK_SIZE))
        with tempfile.TemporaryDirectory(prefix="ps5_chunk_") as tmp, file_path.open(
            "rb"
        ) as src:
            chunk_file = Path(tmp) / "chunk.bin"
            for idx in range(total_chunks):
                _check_cancel(cancel_event)
                data = src.read(CHUNK_SIZE)
                expected = min(CHUNK_SIZE, size - idx * CHUNK_SIZE)
                if len(data) != expected:
                    raise GarlicJobError(
                        f"El archivo '{safe_name}' cambió durante la subida."
                    )
                chunk_file.write_bytes(data)

                chunk_url = f"{self.origin}/api/upload/{upload_id}/chunk/{idx}"
                for attempt in range(3):
                    pause = float(1 << attempt)
                    try:
                        c_status, c_hdrs, c_body = self._run_curl(
                            [
                                "-X",
                                "POST",
                                "-H",
                                "Content-Type: application/octet-stream",
                                "--data-binary",
                                f"@{chunk_file.as_posix()}",
                                chunk_url,
                            ],
                            timeout=300,
                            cancel_event=cancel_event,
                        )
                        if 200 <= c_status < 300:
                            break
                        if c_status == 429:
                            ra = c_hdrs.get("retry-after", "30")
                            pause = float(
                                max(3, min(600, int(ra) if ra.isdigit() else 30))
                            )
                        err = _format_refusal(
                            c_status, c_body.decode("utf-8", errors="replace")
                        )
                    except GarlicJobCancelled:
                        raise
                    except GarlicJobError as exc:
                        err = exc
                    if attempt == 2:
                        raise err
                    _sleep_cancellable(pause, cancel_event)

                on_chunk_sent(len(data))

        c_status, _, c_body = self._run_curl(
            ["-X", "POST", f"{self.origin}/api/upload/{upload_id}/complete"],
            timeout=60,
            cancel_event=cancel_event,
        )
        if not (200 <= c_status < 300):
            raise _format_refusal(c_status, c_body.decode("utf-8", errors="replace"))
        return upload_id

    def run_job(
        self,
        *,
        operation: str,
        platform: str,
        inputs: list[Path],
        account_hex_be: str = "",
        output_zip: Path,
        cancel_event: Optional[threading.Event] = None,
        on_log: Optional[Callable[[str], None]] = None,
        on_progress: Optional[Callable[[JobProgress], None]] = None,
    ) -> str:
        """
        Ejecuta un trabajo completo en GarlicSaves (decrypt / encrypt / resign)
        y guarda el ZIP resultante en output_zip. Devuelve el job_id.
        """
        log = on_log or (lambda m: None)
        prog = on_progress or (lambda p: None)

        op = operation.strip().lower()
        plat = platform.strip().lower()
        if op not in ("decrypt", "encrypt", "resign"):
            raise GarlicJobError(f"Operación no soportada: {operation}")
        if plat not in ("ps5", "ps4"):
            raise GarlicJobError(f"Plataforma no soportada: {platform}")
        if not inputs:
            raise GarlicJobError("No se proporcionaron archivos de entrada.")
        for p in inputs:
            if not p.is_file():
                raise GarlicJobError(f"Archivo no encontrado: {p}")

        total_bytes = sum(p.stat().st_size for p in inputs)
        timeout_minutes = 60 + 60 * (total_bytes // (256 * MIB))
        deadline = time.monotonic() + timeout_minutes * 60

        # 1. Subir por bloques si el envío supera 10 MiB
        upload_ids: list[str] = []
        if total_bytes > CHUNK_SIZE:
            sent_total = 0
            log(
                f"Subiendo {total_bytes / MIB:.1f} MiB en bloques de 10 MiB a GarlicSaves..."
            )

            def _on_chunk(n: int) -> None:
                nonlocal sent_total
                sent_total += n
                pct = min(40.0, (sent_total / total_bytes) * 40.0)
                prog(
                    JobProgress(
                        phase="upload",
                        percent=round(pct, 1),
                        detail=f"Subiendo: {sent_total / MIB:.1f} / {total_bytes / MIB:.1f} MiB",
                    )
                )

            for fpath in inputs:
                upload_ids.append(
                    self._upload_chunked_file(
                        fpath, on_chunk_sent=_on_chunk, cancel_event=cancel_event
                    )
                )
        else:
            prog(
                JobProgress(
                    phase="upload",
                    percent=15.0,
                    detail=f"Enviando {len(inputs)} archivo(s)...",
                )
            )

        # 2. Crear trabajo en POST /api/v1/jobs
        form_args: list[str] = [
            "-X",
            "POST",
            "-F",
            f"operation={op}",
            "-F",
            f"platform={plat}",
        ]
        if op == "decrypt":
            form_args.extend(["-F", "include_sce_sys=true"])
        else:
            sfo_acc = sfo_account_id(account_hex_be)
            form_args.extend(["-F", f"account_id={sfo_acc}"])

        if upload_ids:
            form_args.extend(["-F", f"upload_ids={json.dumps(upload_ids)}"])
        else:
            for fpath in inputs:
                safe_name = re.sub(r'["\r\n;,]', "_", fpath.name)
                form_args.extend(
                    [
                        "-F",
                        f'files=@"{fpath.resolve().as_posix()}";filename="{safe_name}"',
                    ]
                )

        form_args.append(f"{self.origin}/api/v1/jobs")

        status, _, body = self._run_curl(
            form_args, timeout=300, cancel_event=cancel_event
        )
        if not (200 <= status < 300):
            raise _format_refusal(status, body.decode("utf-8", errors="replace"))

        try:
            created = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise GarlicJobError(
                f"Respuesta inválida creando trabajo (HTTP {status})."
            ) from exc

        job_id = str(created.get("job_id") or "")
        job_token = str(created.get("job_token") or "")
        if not job_id:
            raise GarlicJobError("GarlicSaves no devolvió job_id.")

        log(f"Trabajo '{op}' ({plat.upper()}) creado en GarlicSaves: {job_id}")
        prog(
            JobProgress(
                phase="queued",
                percent=45.0,
                detail=f"Trabajo {job_id} en cola...",
                job_id=job_id,
            )
        )

        # 3. Seguimiento GET /api/v1/jobs/{job_id}
        seen_logs = 0
        pauses = (2, 5, 10, 20, 30, 30)
        token_hdr = ["-H", f"X-Job-Token: {job_token}"] if job_token else []

        while True:
            _check_cancel(cancel_event)
            if time.monotonic() >= deadline:
                raise GarlicJobError(
                    f"Tiempo agotado esperando '{op}' tras {timeout_minutes} minutos."
                )

            answer = None
            for attempt in range(len(pauses) + 1):
                try:
                    p_status, _, p_body = self._run_curl(
                        [*token_hdr, f"{self.origin}/api/v1/jobs/{job_id}"],
                        timeout=30,
                        cancel_event=cancel_event,
                    )
                    if 200 <= p_status < 300:
                        answer = json.loads(p_body.decode("utf-8", errors="replace"))
                        break
                    if p_status == 429 or p_status >= 500:
                        reason = f"HTTP {p_status}"
                    else:
                        raise _format_refusal(
                            p_status, p_body.decode("utf-8", errors="replace")
                        )
                except GarlicJobCancelled:
                    raise
                except (GarlicJobError, ValueError) as exc:
                    reason = str(exc)

                if attempt >= len(pauses):
                    raise GarlicJobError(
                        f"GarlicSaves dejó de responder sobre {job_id} ({reason})."
                    )
                wait_s = pauses[attempt]
                log(
                    f"[worker] Estado temporalmente inaccesible ({reason}), reintentando en {wait_s}s..."
                )
                _sleep_cancellable(wait_s, cancel_event)

            assert isinstance(answer, dict)
            entries = answer.get("logs") if isinstance(answer.get("logs"), list) else []
            for entry in entries[seen_logs:]:
                if isinstance(entry, dict) and entry.get("msg"):
                    log(f"[worker] {entry['msg']}")
            seen_logs = len(entries)

            jstatus = str(answer.get("status") or "")
            q_pos = answer.get("queue_position")
            q_tot = answer.get("queue_total")

            if jstatus == "done":
                prog(
                    JobProgress(
                        phase="download",
                        percent=85.0,
                        detail="Descargando resultado...",
                        job_id=job_id,
                    )
                )
                break
            if jstatus == "failed":
                err_txt = str(
                    answer.get("error") or f"El trabajo {op} falló en el worker."
                )
                raise GarlicJobError(err_txt)
            if jstatus == "queued":
                pos_txt = f" (posición {q_pos} de {q_tot})" if q_pos else ""
                prog(
                    JobProgress(
                        phase="queued",
                        percent=50.0,
                        detail=f"{op}: en cola{pos_txt}...",
                        job_id=job_id,
                        queue_position=int(q_pos) if isinstance(q_pos, int) else None,
                        queue_total=int(q_tot) if isinstance(q_tot, int) else None,
                    )
                )
                _sleep_cancellable(4.0, cancel_event)
            elif jstatus == "running":
                prog(
                    JobProgress(
                        phase="running",
                        percent=70.0,
                        detail=f"{op}: procesando en worker...",
                        job_id=job_id,
                    )
                )
                _sleep_cancellable(2.5, cancel_event)
            else:
                raise GarlicJobError(f"Estado inesperado de trabajo: {jstatus!r}")

        # 4. Descargar resultado GET /api/v1/jobs/{job_id}/result
        output_zip = Path(output_zip).expanduser().resolve()
        output_zip.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = output_zip.with_name(f".{output_zip.name}.{os.getpid()}.part")

        try:
            d_status, d_hdrs, _ = self._run_curl(
                [*token_hdr, f"{self.origin}/api/v1/jobs/{job_id}/result"],
                timeout=300,
                cancel_event=cancel_event,
                output_file=tmp_out,
            )
            if not (200 <= d_status < 300):
                raw_err = (
                    tmp_out.read_text(encoding="utf-8", errors="replace")[:4096]
                    if tmp_out.is_file()
                    else ""
                )
                raise _format_refusal(d_status, raw_err)

            dl_size = tmp_out.stat().st_size if tmp_out.is_file() else 0
            expected_len = (
                int(d_hdrs["content-length"])
                if d_hdrs.get("content-length", "").isdigit()
                else None
            )
            if dl_size == 0 or (expected_len is not None and dl_size != expected_len):
                raise GarlicJobError(
                    "GarlicSaves devolvió un archivo de resultado incompleto o vacío."
                )
            os.replace(tmp_out, output_zip)
        finally:
            tmp_out.unlink(missing_ok=True)

        return job_id


# ---------------------------------------------------------------------------
# Gestión del espacio de trabajo _Lab/ y aplicación segura a Backups_PS5/
# ---------------------------------------------------------------------------


def _safe_extract_zip(zip_path: Path, target_dir: Path) -> int:
    target_root = target_dir.resolve()
    target_root.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            parts = [
                p
                for p in PurePosixPath(info.filename.replace("\\", "/")).parts
                if p not in ("", ".", "/", "\\")
            ]
            if not parts or any(p == ".." for p in parts):
                raise GarlicJobError(f"Ruta insegura dentro del ZIP: {info.filename}")
            dest = (target_root.joinpath(*parts)).resolve()
            if not dest.is_relative_to(target_root):
                raise GarlicJobError(
                    f"Ruta fuera de destino dentro del ZIP: {info.filename}"
                )
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, dest.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            count += 1
    return count


def _zip_directory(source_dir: Path, zip_path: Path) -> Path:
    root = source_dir.resolve()
    files = sorted(p for p in root.rglob("*") if p.is_file())
    if not files:
        raise GarlicJobError(f"La carpeta '{root}' no contiene archivos para cifrar.")
    with zipfile.ZipFile(
        zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
    ) as zf:
        for fpath in files:
            rel = fpath.relative_to(root).as_posix()
            zf.write(fpath, rel)
    return zip_path


def discover_lab_workspaces(backup_root: Path) -> list[LabWorkspace]:
    lab_root = Path(backup_root).expanduser().resolve() / LAB_DIR_NAME
    if not lab_root.is_dir():
        return []
    found: list[LabWorkspace] = []
    for meta_path in sorted(lab_root.rglob(LAB_META_NAME)):
        ws_dir = meta_path.parent
        files_dir = ws_dir / "files"
        if not files_dir.is_dir():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                found.append(LabWorkspace(ws_dir, files_dir, meta_path, meta))
        except (OSError, ValueError):
            continue
    found.sort(key=lambda w: str(w.meta.get("decrypted_at") or ""), reverse=True)
    return found


def _extract_encrypted_slot_files(
    result_zip: Path, expected_names: list[str], platform: str
) -> dict[str, bytes]:
    """Extrae del ZIP resultado los archivos cifrados y los mapea a los nombres de slot originales."""
    with zipfile.ZipFile(result_zip, "r") as zf:
        members = [i for i in zf.infolist() if not i.is_dir()]
        if not members:
            raise GarlicJobError(
                "El ZIP devuelto por GarlicSaves no contiene archivos."
            )

        if platform.upper() == "PS5":
            if len(members) != 1:
                raise GarlicJobError(
                    f"Se esperaba 1 contenedor cifrado PS5, pero llegaron {len(members)}."
                )
            data = zf.read(members[0])
            if len(data) < 0x1000 or data.startswith(b"PK"):
                raise GarlicJobError(
                    "El resultado descargado no parece un contenedor cifrado válido."
                )
            target_name = (
                expected_names[0]
                if expected_names
                else PurePosixPath(members[0].filename).name
            )
            return {target_name: data}

        # PS4: emparejar .bin con el compañero .bin original y el archivo principal con la imagen original
        bins = [m for m in members if m.filename.lower().endswith(".bin")]
        mains = [m for m in members if not m.filename.lower().endswith(".bin")]
        mapped: dict[str, bytes] = {}
        exp_bins = [n for n in expected_names if n.lower().endswith(".bin")]
        exp_mains = [n for n in expected_names if not n.lower().endswith(".bin")]

        if len(mains) == 1 and len(exp_mains) == 1:
            mapped[exp_mains[0]] = zf.read(mains[0])
        else:
            for m in mains:
                mapped[PurePosixPath(m.filename).name] = zf.read(m)

        if len(bins) == 1 and len(exp_bins) == 1:
            mapped[exp_bins[0]] = zf.read(bins[0])
        else:
            for m in bins:
                mapped[PurePosixPath(m.filename).name] = zf.read(m)
        return mapped


def _rewrite_backup_manifest(
    dest_dir: Path,
    *,
    entry_id: int,
    user_id_hex: str,
    user_name: str,
    account_id_hex: Optional[str],
    title_id: str,
    game_name: str,
    save_type: str,
    platform: str,
    file_names: list[str],
) -> Path:
    source_prefix = f"/user/home/{user_id_hex}/{save_type}/{title_id}/"
    files_meta: list[dict] = []
    total_size = 0
    for rel_name in file_names:
        fpath = dest_dir / Path(rel_name)
        st = fpath.stat()
        total_size += st.st_size
        rel_posix = PurePosixPath(rel_name).as_posix()
        ps5_path = source_prefix + rel_posix
        files_meta.append(
            {
                "path": ps5_path,
                "file": PurePosixPath(rel_posix).name,
                "relative_file": rel_posix,
                "size": st.st_size,
                "sha256": _file_sha256(fpath),
                "header": _build_gfp5_file_header(
                    entry_id, ps5_path, st.st_size, st.st_mtime
                ),
            }
        )

    final_hdr = _build_gfp5_final_header(entry_id)
    now_ts = int(time.time())
    doc = {
        "format": "ps5-media-extractor-save-backup",
        "version": BACKUP_FORMAT_VERSION,
        "backed_up_at": datetime.now().isoformat(timespec="seconds"),
        "entry_id": entry_id,
        "user_id": user_id_hex,
        "user_name": user_name,
        "account_id": account_id_hex,
        "title_id": title_id,
        "game_name": game_name,
        "save_type": save_type,
        "platform": platform,
        "source_path": source_prefix,
        "expected_size": total_size,
        "last_modified_time": now_ts,
        "files": files_meta,
        "final_header": final_hdr,
        str(entry_id): {"files": files_meta, "final_header": final_hdr},
    }
    manifest_path = dest_dir / BACKUP_MANIFEST_NAME
    tmp = dest_dir / f"{BACKUP_MANIFEST_NAME}.tmp"
    tmp.write_text(
        json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.replace(tmp, manifest_path)
    return manifest_path


# ---------------------------------------------------------------------------
# Operaciones de alto nivel del Laboratorio (Decrypt / Encrypt / Resign)
# ---------------------------------------------------------------------------


def decrypt_backup_to_lab(
    client: GarlicJobsClient,
    backup: LocalSaveBackup,
    backup_root: Path,
    *,
    slot_names: Optional[list[str]] = None,
    cancel_event: Optional[threading.Event] = None,
    on_log: Optional[Callable[[str], None]] = None,
    on_progress: Optional[Callable[[JobProgress], None]] = None,
) -> list[Path]:
    """Descifra uno o todos los slots de un respaldo local hacia Backups_PS5/_Lab/.../files/."""
    log = on_log or (lambda m: None)
    slots = group_backup_slots(backup)
    if slot_names:
        wanted = set(slot_names)
        slots = [s for s in slots if s["slot_name"] in wanted]
    if not slots:
        raise GarlicJobError("No se encontraron slots válidos en ese respaldo.")

    user_folder = sanitize_windows_component(
        f"{backup.user_name} [{backup.user_id_hex}]", fallback=backup.user_id_hex
    )
    game_folder = sanitize_windows_component(
        f"{backup.game_name} [{backup.title_id}]", fallback=backup.title_id
    )
    base_lab = (
        Path(backup_root).expanduser().resolve()
        / LAB_DIR_NAME
        / user_folder
        / game_folder
        / backup.platform
    )

    created_dirs: list[Path] = []
    with tempfile.TemporaryDirectory(prefix="ps5_lab_dec_") as tmp:
        for idx, slot in enumerate(slots, 1):
            sname = slot["slot_name"]
            log(
                f"Descifrando slot {idx}/{len(slots)}: {backup.game_name} -> {sname} ({backup.platform})..."
            )
            out_zip = Path(tmp) / f"dec_{idx}.zip"
            job_id = client.run_job(
                operation="decrypt",
                platform=backup.platform.lower(),
                inputs=slot["files"],
                output_zip=out_zip,
                cancel_event=cancel_event,
                on_log=log,
                on_progress=on_progress,
            )

            safe_slot = sanitize_windows_component(sname, fallback=f"slot_{idx}")
            ws_dir = base_lab / safe_slot
            files_dir = ws_dir / "files"
            if files_dir.exists():
                shutil.rmtree(files_dir)
            extracted = _safe_extract_zip(out_zip, files_dir)

            meta = {
                "decrypted_at": datetime.now().isoformat(timespec="seconds"),
                "job_id": job_id,
                "slot_name": sname,
                "original_files": [
                    str(it.get("relative_file") or it.get("file"))
                    for it in slot["items"]
                ],
                "backup_dir": str(backup.backup_dir),
                "user_id": backup.user_id_hex,
                "user_name": backup.user_name,
                "account_id": backup.account_id_hex,
                "title_id": backup.title_id,
                "game_name": backup.game_name,
                "save_type": backup.save_type,
                "platform": backup.platform,
                "extracted_count": extracted,
            }
            (ws_dir / LAB_META_NAME).write_text(
                json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            log(f"Descifrado listo ({extracted} archivos) en: {files_dir}")
            created_dirs.append(ws_dir)

    return created_dirs


def encrypt_workspace(
    client: GarlicJobsClient,
    workspace: LabWorkspace,
    backup_root: Path,
    *,
    target_account_hex: str,
    target_user_hex: Optional[str] = None,
    target_user_name: Optional[str] = None,
    apply_to_backup: bool = False,
    keep_history: int = 3,
    cancel_event: Optional[threading.Event] = None,
    on_log: Optional[Callable[[str], None]] = None,
    on_progress: Optional[Callable[[JobProgress], None]] = None,
) -> Path:
    """
    Cifra una carpeta descifrada de _Lab/ usando GarlicSaves.
    Si apply_to_backup=True, archiva la copia previa en _Historial/*.zip,
    actualiza el respaldo en Backups_PS5/ y recalcula .ps5backup.json listo para Restaurar.
    """
    log = on_log or (lambda m: None)
    prog = on_progress or (lambda p: None)
    meta = workspace.meta
    platform = str(meta.get("platform") or "PS5").upper()
    save_type = str(
        meta.get("save_type")
        or ("savedata_prospero" if platform == "PS5" else "savedata")
    )
    title_id = str(meta.get("title_id") or "")
    game_name = str(meta.get("game_name") or title_id)
    orig_files = list(meta.get("original_files") or [])

    with tempfile.TemporaryDirectory(prefix="ps5_lab_enc_") as tmp:
        input_zip = (
            Path(tmp)
            / f"{sanitize_windows_component(workspace.workspace_dir.name, fallback='save')}.zip"
        )
        log(f"Empaquetando carpeta editada ({workspace.files_dir.name})...")
        _zip_directory(workspace.files_dir, input_zip)

        result_zip = Path(tmp) / "encrypted_result.zip"
        client.run_job(
            operation="encrypt",
            platform=platform.lower(),
            inputs=[input_zip],
            account_hex_be=target_account_hex,
            output_zip=result_zip,
            cancel_event=cancel_event,
            on_log=log,
            on_progress=on_progress,
        )

        prog(
            JobProgress(
                phase="apply", percent=95.0, detail="Guardando contenedor cifrado..."
            )
        )
        encrypted_map = _extract_encrypted_slot_files(result_zip, orig_files, platform)

        # Guardar siempre una copia en _Lab/Encrypted/
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        enc_out = (
            Path(backup_root).expanduser().resolve()
            / LAB_DIR_NAME
            / "Encrypted"
            / f"{stamp}_{sanitize_windows_component(title_id or 'SAVE')}_{sanitize_windows_component(workspace.workspace_dir.name)}"
        )
        enc_out.mkdir(parents=True, exist_ok=True)
        for fname, data in encrypted_map.items():
            dst = enc_out / Path(fname).name
            dst.write_bytes(data)

        if not apply_to_backup:
            log(f"Partida cifrada guardada en: {enc_out}")
            return enc_out

        # Aplicar al respaldo local (archivando primero el original en _Historial/)
        orig_backup_dir = Path(str(meta.get("backup_dir") or "")).expanduser()
        u_hex = (target_user_hex or str(meta.get("user_id") or "")).lower()
        u_name = target_user_name or str(meta.get("user_name") or u_hex)
        if not re.fullmatch(r"[0-9a-f]{8}", u_hex):
            raise GarlicJobError(
                "Para aplicar al respaldo local se requiere un usuario de consola válido."
            )

        same_user = (
            u_hex == str(meta.get("user_id") or "").lower()
        ) and orig_backup_dir.is_dir()
        if same_user:
            dest_dir = orig_backup_dir.resolve()
        else:
            user_folder = sanitize_windows_component(
                f"{u_name} [{u_hex}]", fallback=u_hex
            )
            game_folder = sanitize_windows_component(
                f"{game_name} [{title_id}]", fallback=title_id
            )
            dest_dir = (
                Path(backup_root).expanduser().resolve()
                / user_folder
                / game_folder
                / platform
            )
            dest_dir.mkdir(parents=True, exist_ok=True)

        existing_manifest_path = dest_dir / BACKUP_MANIFEST_NAME
        existing_manifest = None
        if existing_manifest_path.is_file():
            try:
                existing_manifest = json.loads(
                    existing_manifest_path.read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                existing_manifest = None
            if keep_history > 0:
                archived = _archive_existing_backup(dest_dir, keep_history)
                if archived is not None:
                    log(f"Copia original archivada en historial: {archived.name}")

        # Escribir los archivos del slot recifrado
        written_rels: list[str] = []
        for rel_name, data in encrypted_map.items():
            target_file = dest_dir / Path(rel_name)
            target_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_f = target_file.with_name(target_file.name + ".tmp")
            tmp_f.write_bytes(data)
            os.replace(tmp_f, target_file)
            written_rels.append(PurePosixPath(rel_name).as_posix())

        # Preservar otros slots del mismo respaldo si el juego tenía varios
        all_rels = list(written_rels)
        if isinstance(existing_manifest, dict):
            for prev_it in existing_manifest.get("files", []):
                prev_rel = PurePosixPath(
                    str(prev_it.get("relative_file") or prev_it.get("file") or "")
                ).as_posix()
                if (
                    prev_rel
                    and prev_rel not in all_rels
                    and (dest_dir / Path(prev_rel)).is_file()
                ):
                    all_rels.append(prev_rel)

        entry_id = (
            int(existing_manifest.get("entry_id", 100001))
            if isinstance(existing_manifest, dict)
            else 100001
        )
        _rewrite_backup_manifest(
            dest_dir,
            entry_id=entry_id,
            user_id_hex=u_hex,
            user_name=u_name,
            account_id_hex=target_account_hex.lower(),
            title_id=title_id,
            game_name=game_name,
            save_type=save_type,
            platform=platform,
            file_names=all_rels,
        )
        log(f"Respaldo actualizado y listo para Restaurar en: {dest_dir}")
        return dest_dir


def resign_backup(
    client: GarlicJobsClient,
    backup: LocalSaveBackup,
    backup_root: Path,
    *,
    target_account_hex: str,
    target_user_hex: Optional[str] = None,
    target_user_name: Optional[str] = None,
    keep_history: int = 3,
    cancel_event: Optional[threading.Event] = None,
    on_log: Optional[Callable[[str], None]] = None,
    on_progress: Optional[Callable[[JobProgress], None]] = None,
) -> Path:
    """
    Resigna todos los slots de un respaldo hacia otra cuenta PSN.
    - Si se indica target_user_hex (usuario de tu consola), crea/actualiza un respaldo
      directamente restaurable en Backups_PS5/<DestUser>/<Game>/<Plat>/.
    - Si es un Account ID externo manual, guarda el resultado en Backups_PS5/_Lab/Resigned/.
    """
    log = on_log or (lambda m: None)
    slots = group_backup_slots(backup)
    if not slots:
        raise GarlicJobError("El respaldo no contiene slots para resignar.")

    # Destino final
    is_console_user = bool(
        target_user_hex and re.fullmatch(r"[0-9a-fA-F]{8}", target_user_hex)
    )
    if is_console_user:
        assert target_user_hex is not None
        u_hex = target_user_hex.lower()
        u_name = target_user_name or u_hex
        user_folder = sanitize_windows_component(f"{u_name} [{u_hex}]", fallback=u_hex)
        game_folder = sanitize_windows_component(
            f"{backup.game_name} [{backup.title_id}]", fallback=backup.title_id
        )
        dest_dir = (
            Path(backup_root).expanduser().resolve()
            / user_folder
            / game_folder
            / backup.platform
        )
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest_dir = (
            Path(backup_root).expanduser().resolve()
            / LAB_DIR_NAME
            / "Resigned"
            / f"{stamp}_{backup.title_id}_{target_account_hex.lower()}"
        )

    dest_dir.mkdir(parents=True, exist_ok=True)
    if (
        is_console_user
        and keep_history > 0
        and (dest_dir / BACKUP_MANIFEST_NAME).is_file()
    ):
        archived = _archive_existing_backup(dest_dir, keep_history)
        if archived is not None:
            log(f"Versión anterior del usuario destino archivada: {archived.name}")

    written_rels: list[str] = []
    with tempfile.TemporaryDirectory(prefix="ps5_lab_resign_") as tmp:
        for idx, slot in enumerate(slots, 1):
            log(
                f"Resignando slot {idx}/{len(slots)}: {backup.game_name} -> {slot['slot_name']}..."
            )
            out_zip = Path(tmp) / f"resigned_{idx}.zip"
            client.run_job(
                operation="resign",
                platform=backup.platform.lower(),
                inputs=slot["files"],
                account_hex_be=target_account_hex,
                output_zip=out_zip,
                cancel_event=cancel_event,
                on_log=log,
                on_progress=on_progress,
            )
            expected_rels = [
                str(it.get("relative_file") or it.get("file")) for it in slot["items"]
            ]
            mapped = _extract_encrypted_slot_files(
                out_zip, expected_rels, backup.platform
            )
            for rel_name, data in mapped.items():
                dst = dest_dir / Path(rel_name)
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp_f = dst.with_name(dst.name + ".tmp")
                tmp_f.write_bytes(data)
                os.replace(tmp_f, dst)
                written_rels.append(PurePosixPath(rel_name).as_posix())

    if is_console_user:
        assert target_user_hex is not None
        _rewrite_backup_manifest(
            dest_dir,
            entry_id=100000 + (abs(hash((target_user_hex, backup.title_id))) % 50000),
            user_id_hex=target_user_hex.lower(),
            user_name=target_user_name or target_user_hex.lower(),
            account_id_hex=target_account_hex.lower(),
            title_id=backup.title_id,
            game_name=backup.game_name,
            save_type=backup.save_type,
            platform=backup.platform,
            file_names=written_rels,
        )
        log(f"Respaldo resignado listo para Restaurar en: {dest_dir}")
    else:
        log(f"Archivos resignados guardados en: {dest_dir}")
    return dest_dir


def resolve_snapshot_users(backup_root: Path) -> list[dict]:
    """Devuelve los usuarios de tus snapshots con su PSN Account ID 16-hex listo para Encrypt/Resign."""
    snapshots = load_console_snapshots(backup_root)
    if not snapshots:
        return []
    snap = snapshots[0]
    users_out: list[dict] = []
    for uid_hex, urow in snap.users_by_hex.items():
        acc_hex = ""
        uuid_val = urow.get("uuid")
        if (
            isinstance(uuid_val, str)
            and ACCOUNT_HEX_RE.fullmatch(uuid_val)
            and int(uuid_val, 16)
        ):
            acc_hex = uuid_val.lower()
        elif urow.get("account_id"):
            try:
                num = int(urow["account_id"])
                if num < 0:
                    num += 1 << 64
                if 0 < num < (1 << 64):
                    acc_hex = f"{num:016x}"
            except (TypeError, ValueError):
                pass
        if not acc_hex:
            continue
        name = str(urow.get("user_name") or urow.get("online_id") or uid_hex).strip()
        users_out.append(
            {
                "user_id_hex": uid_hex,
                "user_name": name,
                "account_id_hex": acc_hex,
                "is_owner": bool(urow.get("target_owner")),
            }
        )
    users_out.sort(key=lambda u: (0 if u["is_owner"] else 1, u["user_name"].lower()))
    return users_out

