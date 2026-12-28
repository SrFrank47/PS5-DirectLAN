#!/usr/bin/env python3
"""
Gestión de configuración persistente, vinculación de dispositivo con GarlicSaves
(/api/v1/device/code -> /api/v1/device/token) y emparejamientos por consola.

Totalmente desacoplado de la interfaz (reutilizable desde CLI o GUI).
GPL-3.0-or-later
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .oracle_relay import (
    DEFAULT_SERVER_URL,
    USER_AGENT,
    OracleConfig,
    load_oracle_config,
)

DEFAULT_DATA_DIR = Path("ps5_media_data")
DEFAULT_OUT_DIR = Path("Descargas_PS5")
DEFAULT_BACKUP_DIR = Path("Backups_PS5")


@dataclass
class AppSettings:
    configured: bool = False
    use_remote_oracle: bool = True
    server_url: str = DEFAULT_SERVER_URL
    proxy_url: str = ""
    worker_key: str = ""
    installation_id: str = ""
    authorized_user: str = ""
    oracle_host: str = "192.168.0.125"
    oracle_port: int = 9022
    output_dir: str = str(DEFAULT_OUT_DIR)
    backup_dir: str = str(DEFAULT_BACKUP_DIR)
    keep_history: int = 3
    prefer_ipv6: str = "auto"
    known_consoles: dict[str, dict] = field(default_factory=dict)


    def to_oracle_config(self) -> OracleConfig:
        if self.use_remote_oracle and not self.worker_key.strip():
            raise ValueError("No hay credenciales de GarlicSaves configuradas.")
        return OracleConfig(
            use_remote=self.use_remote_oracle,
            server_url=self.server_url or DEFAULT_SERVER_URL,
            worker_key=self.worker_key.strip(),
            proxy_url=self.proxy_url.strip(),
            local_host=self.oracle_host.strip() or "192.168.0.125",
            local_port=int(self.oracle_port or 9022),
        )


def settings_file(data_dir: Path = DEFAULT_DATA_DIR) -> Path:
    return Path(data_dir).expanduser().resolve() / "settings.json"


def pairing_prefix_path(data_dir: Path, host_id: str) -> Path:
    clean_id = re.sub(r"[^0-9A-Fa-f]", "", host_id).upper()
    if len(clean_id) != 12:
        raise ValueError(f"hostId inválido: {host_id!r}")
    return Path(data_dir).expanduser().resolve() / "pairings" / f"{clean_id}.prefix"


def console_work_dir(data_dir: Path, host_id: str) -> Path:
    clean_id = re.sub(r"[^0-9A-Fa-f]", "", host_id).upper() or "DEFAULT"
    return Path(data_dir).expanduser().resolve() / "cache" / clean_id


def console_cached_metadata(data_dir: Path, host_id: str) -> Path:
    return console_work_dir(data_dir, host_id) / "Transfer-Metadata" / "metadata.db"


def load_app_settings(data_dir: Path = DEFAULT_DATA_DIR) -> AppSettings:
    path = settings_file(data_dir)
    if not path.is_file():
        return AppSettings()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return AppSettings()
    if not isinstance(raw, dict):
        return AppSettings()

    defaults = asdict(AppSettings())
    merged = {k: raw.get(k, v) for k, v in defaults.items()}
    return AppSettings(**merged)


def save_app_settings(settings: AppSettings, data_dir: Path = DEFAULT_DATA_DIR) -> Path:
    path = settings_file(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(asdict(settings), handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return path


def save_account_id_as_prefix(account_id_decimal: str, destination: Path) -> Path:
    """
    Convierte un PSN Account ID decimal en el prefijo SHA-256 de 32 bytes usado en 0x91
    y lo guarda en disco sin almacenar el Account ID en texto plano.
    """
    value = account_id_decimal.strip()
    if not re.fullmatch(r"[0-9]+", value):
        raise ValueError(
            "El PSN Account ID debe ser un número entero decimal (sin espacios ni letras)."
        )
    number = int(value, 10)
    if not 0 <= number < (1 << 64):
        raise ValueError("El PSN Account ID está fuera del rango de 64 bits.")
    prefix = hashlib.sha256(number.to_bytes(8, "big")).digest()
    destination = Path(destination).expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".prefix-", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(prefix)
        os.replace(tmp, destination)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return destination


# ---------------------------------------------------------------------------
# Detección de configuraciones previas (SaveGarage / GarlicTransfer) en Windows
# ---------------------------------------------------------------------------


def detect_external_configs() -> list[dict]:
    """
    Busca instalaciones existentes de SaveGarage o GarlicTransfer con workerKey
    para ofrecer importación en 1 paso durante la configuración inicial.
    """
    candidates: list[tuple[str, Path]] = []
    local_app = os.environ.get("LOCALAPPDATA")
    roaming_app = os.environ.get("APPDATA")
    cwd = Path.cwd()

    if local_app:
        candidates.append(
            ("SaveGarage", Path(local_app) / "SaveGarage" / "config.json")
        )
        candidates.append(
            (
                "GarlicTransfer (LocalAppData)",
                Path(local_app) / "GarlicTransfer" / "config.ini",
            )
        )
    if roaming_app:
        candidates.append(
            (
                "GarlicTransfer (AppData)",
                Path(roaming_app) / "GarlicTransfer" / "config.ini",
            )
        )

    candidates.append(
        ("GarlicTransfer (repositorio local)", cwd / "GarlicTransfer" / "config.ini")
    )

    found: list[dict] = []
    seen: set[Path] = set()
    for label, path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            parsed = _read_external_credentials(resolved)
        except Exception:
            continue
        if parsed and parsed.get("worker_key"):
            found.append(
                {
                    "label": label,
                    "path": resolved,
                    **parsed,
                }
            )
    return found


def _read_external_credentials(path: Path) -> Optional[dict]:
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        gs = data.get("garlicSaves", data)
        if not isinstance(gs, dict):
            return None
        key = str(gs.get("workerKey") or gs.get("worker_key") or "").strip()
        if not key:
            return None
        return {
            "worker_key": key,
            "installation_id": str(gs.get("installationId") or "").strip(),
            "authorized_user": str(
                gs.get("username") or gs.get("authorizedUser") or ""
            ).strip(),
            "server_url": str(gs.get("serverUrl") or DEFAULT_SERVER_URL).strip(),
            "proxy_url": str(gs.get("proxyUrl") or "").strip(),
        }

    # config.ini (sin secciones, formato GarlicTransfer)
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith((";", "#", "[")):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip()
    key = values.get("workerKey", "").strip()
    revision = values.get("workerKeyRevision", "2").strip()
    if not key or (revision and revision != "2"):
        return None
    return {
        "worker_key": key,
        "installation_id": values.get("installationId", "").strip(),
        "authorized_user": values.get("authorizedUser", "").strip(),
        "server_url": values.get("serverUrl", "").strip() or DEFAULT_SERVER_URL,
        "proxy_url": values.get("proxyUrl", "").strip(),
    }


def detect_existing_metadata_dbs(data_dir: Path, host_id: str) -> list[Path]:
    """Busca metadata.db previos compatibles para esta consola (caché local o SaveGarage)."""
    results: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        try:
            r = p.resolve()
        except OSError:
            return
        if r not in seen and r.is_file():
            seen.add(r)
            results.append(r)

    _add(console_cached_metadata(data_dir, host_id))
    _add(Path("probe_output") / "Transfer-Metadata" / "metadata.db")

    local_app = os.environ.get("LOCALAPPDATA")
    if local_app and host_id:
        sg_sessions = (
            Path(local_app) / "SaveGarage" / "consoles" / host_id.upper() / "sessions"
        )
        if sg_sessions.is_dir():
            dbs = sorted(
                sg_sessions.glob("*/lib/Transfer-Metadata/metadata.db"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if dbs:
                _add(dbs[0])
    return results


# ---------------------------------------------------------------------------
# Autorización oficial de dispositivo GarlicSaves (replica garlic.rs)
# ---------------------------------------------------------------------------


def _build_opener(proxy_url: str) -> urllib.request.OpenerDirector:
    if proxy_url.strip():
        proxy = proxy_url.strip()
        if "://" not in proxy:
            proxy = f"http://{proxy}"
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    return urllib.request.build_opener()


def _http_json(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    headers: dict[str, str],
    payload: Optional[dict] = None,
    timeout: int = 30,
) -> tuple[int, dict]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    all_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        **headers,
    }
    if body is not None:
        all_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body, headers=all_headers, method=method)
    status = 0
    raw_text = ""
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = resp.status
            raw_text = resp.read(1024 * 1024).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        status = err.code
        raw_text = err.read(1024 * 1024).decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise RuntimeError(f"No se pudo conectar con GarlicSaves: {err}") from err

    try:
        data = json.loads(raw_text) if raw_text else {}
    except ValueError:
        raise RuntimeError(
            f"GarlicSaves devolvió una respuesta inválida (HTTP {status})."
        )
    if not isinstance(data, dict):
        raise RuntimeError(
            f"GarlicSaves devolvió un formato inesperado (HTTP {status})."
        )
    return status, data


def authorize_garlicsaves_device(
    *,
    server_url: str = DEFAULT_SERVER_URL,
    proxy_url: str = "",
    device_name: Optional[str] = None,
    on_pending: Optional[Callable[[str, str, Optional[int]], None]] = None,
) -> dict[str, str]:
    """
    Ejecuta el flujo OAuth Device Code de GarlicSaves (src-tauri/core/src/garlic.rs):
      1) POST /api/v1/device/code  -> user_code + verification_uri
      2) POST /api/v1/device/token -> polling hasta status == "authorized"
    Devuelve {"worker_key", "installation_id", "authorized_user"}.
    """
    origin = (server_url or DEFAULT_SERVER_URL).strip().rstrip("/")
    if not origin.lower().startswith(("http://", "https://")):
        raise ValueError(
            "La URL del servidor GarlicSaves debe empezar por https:// o http://"
        )

    opener = _build_opener(proxy_url)
    name = (device_name or f"PS5Media-{socket.gethostname()}")[:64]

    status, created = _http_json(
        opener, "POST", f"{origin}/api/v1/device/code", {}, {"name": name}
    )
    if not (200 <= status < 300):
        raise RuntimeError(
            str(
                created.get("error")
                or f"No se pudo iniciar la autorización (HTTP {status})"
            )
        )

    device_code = str(created.get("device_code") or "")
    user_code = str(created.get("user_code") or "")
    verification_uri = str(created.get("verification_uri") or "")
    if not device_code or not user_code or not verification_uri:
        raise RuntimeError(
            "GarlicSaves devolvió una solicitud de autorización incompleta."
        )
    if not verification_uri.lower().startswith(("http://", "https://")):
        raise RuntimeError("GarlicSaves devolvió una URL de verificación no segura.")

    expires_in = (
        int(created["expires_in"])
        if isinstance(created.get("expires_in"), (int, float))
        else None
    )
    raw_interval = created.get("interval", 3.0)
    pause = max(
        3.0,
        min(
            60.0, float(raw_interval) if isinstance(raw_interval, (int, float)) else 3.0
        ),
    )

    if on_pending is not None:
        on_pending(user_code, verification_uri, expires_in)

    deadline = time.monotonic() + min(600, expires_in or 600)
    while time.monotonic() < deadline:
        time.sleep(pause)
        status, result = _http_json(
            opener,
            "POST",
            f"{origin}/api/v1/device/token",
            {},
            {"device_code": device_code},
        )
        if (
            status == 202 and result.get("status") == "authorization_pending"
        ) or status == 429:
            continue
        if not (200 <= status < 300):
            raise RuntimeError(
                str(result.get("error") or f"Autorización rechazada (HTTP {status})")
            )

        worker_key = str(result.get("worker_key") or "")
        installation_id = str(result.get("installation_id") or "")
        if (
            result.get("status") != "authorized"
            or not worker_key
            or not installation_id
        ):
            raise RuntimeError("GarlicSaves devolvió credenciales incompletas.")
        return {
            "worker_key": worker_key,
            "installation_id": installation_id,
            "authorized_user": str(result.get("username") or ""),
        }

    raise TimeoutError("El código de autorización expiró; inténtalo de nuevo.")


def verify_garlicsaves_account(
    *,
    server_url: str,
    worker_key: str,
    installation_id: str = "",
    proxy_url: str = "",
) -> dict:
    """Consulta GET /api/v1/account para comprobar si la workerKey sigue activa."""
    if not worker_key.strip():
        return {"state": "unauthorized"}
    origin = (server_url or DEFAULT_SERVER_URL).strip().rstrip("/")
    opener = _build_opener(proxy_url)
    headers = {
        "X-Worker-Key": worker_key.strip(),
        "Cache-Control": "no-store",
    }
    if installation_id.strip():
        headers["X-Installation-Id"] = installation_id.strip()
    try:
        status, data = _http_json(
            opener, "GET", f"{origin}/api/v1/account", headers, timeout=12
        )
    except Exception as exc:
        return {"state": "unavailable", "error": str(exc)}

    if status in (401, 403):
        return {"state": "rejected"}
    if not (200 <= status < 300):
        return {"state": "unavailable", "error": f"HTTP {status}"}
    return {
        "state": "ok",
        "username": str(data.get("username") or ""),
        "supporter": bool(data.get("supporter", False)),
    }
