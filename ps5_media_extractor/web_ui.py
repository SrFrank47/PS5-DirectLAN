#!/usr/bin/env python3
"""
Paso 4A: Interfaz Gráfica Web Local (127.0.0.1) para PS5 DirectLAN.

- Cero dependencias externas adicionales (usa http.server + motores desacoplados).
- Protección CSRF/Origin mediante token aleatorio por sesión (X-PS5-Token).
- Cierre limpio automático con DisconnectPS5 (0x94) al desconectar o cerrar el proceso.

GPL-3.0-or-later
"""

from __future__ import annotations

import atexit
import json
import os
import secrets
import signal
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections import deque
from dataclasses import asdict
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from .desktop_utils import convert_jxr_batch, pick_folder_dialog, scan_jxr_captures
from . import __version__, app_bundle_dir, is_compiled_app

from .app_config import (
    DEFAULT_BACKUP_DIR,
    DEFAULT_DATA_DIR,
    DEFAULT_OUT_DIR,
    AppSettings,
    authorize_garlicsaves_device,
    console_cached_metadata,
    console_work_dir,
    detect_existing_metadata_dbs,
    detect_external_configs,
    load_app_settings,
    pairing_prefix_path,
    save_account_id_as_prefix,
    save_app_settings,
)
from .cli import (
    _find_latest_cached_db,
    _remember_console,
    count_local_status,
    discover_ps5_consoles,
)
from .media_transfer import (
    ConnectionOptions,
    MediaCatalog,
    MediaFilter,
    ReadOnlyMediaSession,
    TransferProgress,
    attach_garlic_repo,
    load_media_catalog,
)
from .garlic_client import GarlicSavesClient, priority_pages
from .garlic_jobs import (
    GarlicJobCancelled,
    GarlicJobsClient,
    JobProgress,
    decrypt_backup_to_lab,
    discover_lab_workspaces,
    encrypt_workspace,
    group_backup_slots,
    resign_backup,
    resolve_snapshot_users,
)
from .oracle_relay import DEFAULT_SERVER_URL, GarlicOracleRelay
from .save_backup import (
    SaveCatalog,
    SaveFilter,
    SaveProgress,
    backup_profiles_on_session,
    backup_saves_on_session,
    build_storage_audit,
    classify_local_backup,
    count_local_saves_status,
    load_save_catalog,
)
from .save_restore import (
    DEFAULT_DISPLAY_NAME,
    DEFAULT_SYSTEM_VERSION,
    build_restore_staging,
    discover_local_backups,
    load_console_snapshots,
    run_restore_server,
    verify_backup_integrity,
)

# ---------------------------------------------------------------------------
# Controlador de estado de la Suite (thread-safe, desacoplado de HTTP)
# ---------------------------------------------------------------------------


class SuiteController:
    def __init__(
        self, data_dir: Path = DEFAULT_DATA_DIR, garlic_dir: Optional[Path] = None
    ) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.garlic_dir = garlic_dir
        self._lock = threading.RLock()
        self.garlic_client = GarlicSavesClient()
        self.session: Optional[ReadOnlyMediaSession] = None
        self.connected_console: Optional[dict] = None
        self.save_catalog: Optional[SaveCatalog] = None

        self.consoles: list[dict] = []
        self.logs: deque[dict] = deque(maxlen=250)

        self.task: dict[str, Any] = {
            "busy": False,
            "kind": "idle",  # idle | connect | pair | media | saves | profiles | restore | device_auth
            "title": "",
            "detail": "",
            "power_prompt": False,
            "percent": 0.0,
            "completed": 0,
            "total": 0,
            "speed_mbps": 0.0,
            "eta_seconds": None,
            "error": "",
            "last_summary": "",
        }
        self.device_auth_info: Optional[dict] = None
        self._restore_stop: Optional[threading.Event] = None
        self._job_cancel: Optional[threading.Event] = None
        self._verify_state: dict[str, Any] = {
            "running": False,
            "done": 0,
            "total": 0,
            "ok_count": 0,
            "current": "",
            "error": "",
            "results": [],
        }

    def log(self, message: str, level: str = "info") -> None:
        entry = {
            "ts": datetime.now().strftime("%H:%M:%S"),
            "level": level,
            "msg": str(message),
        }
        with self._lock:
            self.logs.append(entry)
        print(f"[gui {entry['ts']}] {message}", flush=True)

    def _settings(self) -> AppSettings:
        return load_app_settings(self.data_dir)

    def _media_root(self) -> Path:
        return (
            Path(self._settings().output_dir or DEFAULT_OUT_DIR).expanduser().resolve()
        )

    def _backup_root(self) -> Path:
        return (
            Path(self._settings().backup_dir or DEFAULT_BACKUP_DIR)
            .expanduser()
            .resolve()
        )

    def _start_task(self, kind: str, title: str) -> None:
        with self._lock:
            if self.task["busy"]:
                raise RuntimeError(
                    f"Ya hay una operación en curso ({self.task['title']})."
                )
            self.task.update(
                {
                    "busy": True,
                    "kind": kind,
                    "title": title,
                    "detail": "",
                    "power_prompt": False,
                    "percent": 0.0,
                    "completed": 0,
                    "total": 0,
                    "speed_mbps": 0.0,
                    "eta_seconds": None,
                    "error": "",
                }
            )

    def _finish_task(self, summary: str = "", error: str = "") -> None:
        with self._lock:
            self.task["busy"] = False
            self.task["kind"] = "idle"
            self.task["power_prompt"] = False
            if summary:
                self.task["last_summary"] = summary
                self.task["percent"] = 100.0
            if error:
                self.task["error"] = error

    def _active_metadata_db(self) -> Optional[Path]:
        if (
            self.session is not None
            and self.session.metadata_db_path
            and self.session.metadata_db_path.is_file()
        ):
            return self.session.metadata_db_path
        return _find_latest_cached_db(self.data_dir)

    # ---- Estado general para polling de UI ----

    def get_state(self) -> dict:
        settings = self._settings()
        with self._lock:
            connected = self.session is not None and self.session.catalog is not None
            return {
                "connected": connected,
                "console": self.connected_console if connected else None,
                "consoles": list(self.consoles),
                "task": dict(self.task),
                "device_auth": (
                    dict(self.device_auth_info) if self.device_auth_info else None
                ),
                "restore_active": self._restore_stop is not None
                and not self._restore_stop.is_set(),
                "logs": list(self.logs)[-80:],
                "settings": {
                    "configured": settings.configured,
                    "use_remote_oracle": settings.use_remote_oracle,
                    "server_url": settings.server_url,
                    "authorized_user": settings.authorized_user,
                    "has_worker_key": bool(settings.worker_key),
                    "oracle_host": settings.oracle_host,
                    "oracle_port": settings.oracle_port,
                    "output_dir": settings.output_dir,
                    "backup_dir": settings.backup_dir,
                    "keep_history": settings.keep_history,
                    "prefer_ipv6": settings.prefer_ipv6,
                },
                "external_configs": [
                    {
                        "label": c["label"],
                        "path": str(c["path"]),
                        "authorized_user": c.get("authorized_user", ""),
                    }
                    for c in detect_external_configs()
                ],
                "has_cached_db": self._active_metadata_db() is not None,
                "job_cancellable": self._job_cancel is not None
                and not self._job_cancel.is_set(),
            }

    # ---- Ajustes y vinculación GarlicSaves ----

    def update_settings(self, payload: dict) -> dict:
        s = self._settings()
        if "use_remote_oracle" in payload:
            s.use_remote_oracle = bool(payload["use_remote_oracle"])
        if "server_url" in payload and str(payload["server_url"]).strip():
            s.server_url = str(payload["server_url"]).strip()
        if "worker_key" in payload and str(payload["worker_key"]).strip():
            s.worker_key = str(payload["worker_key"]).strip()
        if "oracle_host" in payload and str(payload["oracle_host"]).strip():
            s.oracle_host = str(payload["oracle_host"]).strip()
        if "oracle_port" in payload and str(payload["oracle_port"]).strip():
            s.oracle_port = int(payload["oracle_port"])
        if "output_dir" in payload and str(payload["output_dir"]).strip():
            s.output_dir = str(payload["output_dir"]).strip()
        if "backup_dir" in payload and str(payload["backup_dir"]).strip():
            s.backup_dir = str(payload["backup_dir"]).strip()
        if "keep_history" in payload:
            s.keep_history = max(0, min(20, int(payload["keep_history"])))
        s.configured = True
        save_app_settings(s, self.data_dir)
        self.garlic_client.invalidate_account()
        self.log("Ajustes guardados correctamente.")
        return {"ok": True}

    def import_external_config(self, path_str: str) -> dict:
        target = Path(path_str).expanduser().resolve()
        for ext in detect_external_configs():
            if Path(ext["path"]).resolve() == target:
                s = self._settings()
                s.use_remote_oracle = True
                s.worker_key = ext["worker_key"]
                s.installation_id = ext.get("installation_id", "")
                s.authorized_user = ext.get("authorized_user", "")
                s.server_url = ext.get("server_url") or DEFAULT_SERVER_URL
                s.proxy_url = ext.get("proxy_url", "")
                s.configured = True
                save_app_settings(s, self.data_dir)
                self.garlic_client.invalidate_account()
                self.log(f"Credenciales importadas desde {ext['label']}.")
                return {"ok": True}
        raise ValueError("No se encontró esa configuración externa.")

    def start_device_auth(self, server_url: str = DEFAULT_SERVER_URL) -> dict:
        self._start_task("device_auth", "Vinculando cuenta de GarlicSaves")
        self.device_auth_info = None

        def _run() -> None:
            try:

                def _on_pending(code: str, uri: str, expires_in: Optional[int]) -> None:
                    with self._lock:
                        self.device_auth_info = {
                            "user_code": code,
                            "verification_uri": uri,
                            "expires_in": expires_in,
                        }
                        self.task["detail"] = (
                            f"Código {code} — confirma en tu navegador"
                        )
                    self.log(f"Código GarlicSaves: {code} ({uri})")
                    try:
                        webbrowser.open(uri)
                    except Exception:
                        pass

                creds = authorize_garlicsaves_device(
                    server_url=server_url or DEFAULT_SERVER_URL, on_pending=_on_pending
                )
                s = self._settings()
                s.use_remote_oracle = True
                s.server_url = server_url or DEFAULT_SERVER_URL
                s.worker_key = creds["worker_key"]
                s.installation_id = creds["installation_id"]
                s.authorized_user = creds["authorized_user"]
                s.configured = True
                save_app_settings(s, self.data_dir)
                self.garlic_client.invalidate_account()
                self.device_auth_info = None
                msg = f"Dispositivo autorizado en GarlicSaves ({s.authorized_user or 'OK'})."
                self.log(msg)
                self._finish_task(summary=msg)
            except Exception as exc:  # noqa: BLE001
                self.device_auth_info = None
                self.log(f"Error en vinculación GarlicSaves: {exc}", "error")
                self._finish_task(error=str(exc))

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    def get_garlic_status(self, force: bool = False) -> dict:
        s = self._settings()
        account = self.garlic_client.read_account(
            server_url=s.server_url,
            worker_key=s.worker_key,
            installation_id=s.installation_id,
            proxy_url=s.proxy_url,
            force=force,
        )
        stats = self.garlic_client.read_stats(
            server_url=s.server_url,
            proxy_url=s.proxy_url,
            force=force,
        )
        if (
            account.get("state") == "ok"
            and account.get("username")
            and account["username"] != s.authorized_user
        ):
            s.authorized_user = account["username"]
            save_app_settings(s, self.data_dir)
        return {
            "use_remote_oracle": s.use_remote_oracle,
            "server_url": s.server_url,
            "account": account,
            "stats": stats,
            "pages": priority_pages(s.server_url),
        }

    def logout_garlicsaves(self) -> dict:
        s = self._settings()
        s.worker_key = ""
        s.installation_id = ""
        s.authorized_user = ""
        save_app_settings(s, self.data_dir)
        self.garlic_client.invalidate_account()
        self.log("Sesión de GarlicSaves cerrada en este equipo.")
        return {"ok": True}

    # ---- Fase A2: Laboratorio de Partidas (Decrypt / Encrypt / Resign) ----

    def _jobs_client(self) -> GarlicJobsClient:
        s = self._settings()
        return GarlicJobsClient(
            server_url=s.server_url,
            worker_key=s.worker_key,
            installation_id=s.installation_id,
            proxy_url=s.proxy_url,
        )

    def get_lab_overview(self) -> dict:
        bak_root = self._backup_root()
        backups = discover_local_backups(bak_root, include_history=False)
        workspaces = discover_lab_workspaces(bak_root)
        users = resolve_snapshot_users(bak_root)

        return {
            "backup_dir": str(bak_root),
            "users": users,
            "backups": [
                {
                    "key": str(b.manifest_path),
                    "platform": b.platform,
                    "title_id": b.title_id,
                    "game_name": b.game_name,
                    "user_id_hex": b.user_id_hex,
                    "user_name": b.user_name,
                    "account_id_hex": b.account_id_hex or "",
                    "size": b.expected_size,
                    "slots": [
                        {"slot_name": s["slot_name"], "size": s["size"]}
                        for s in group_backup_slots(b)
                    ],
                }
                for b in backups
            ],
            "workspaces": [
                {
                    "key": str(w.workspace_dir),
                    "files_dir": str(w.files_dir),
                    "platform": w.meta.get("platform", "PS5"),
                    "title_id": w.meta.get("title_id", ""),
                    "game_name": w.meta.get("game_name", ""),
                    "slot_name": w.meta.get("slot_name", ""),
                    "user_id_hex": w.meta.get("user_id", ""),
                    "user_name": w.meta.get("user_name", ""),
                    "account_id_hex": w.meta.get("account_id") or "",
                    "decrypted_at": w.meta.get("decrypted_at", ""),
                    "extracted_count": w.meta.get("extracted_count", 0),
                }
                for w in workspaces
            ],
        }

    def open_allowed_folder(self, path_str: str) -> dict:
        target = Path(path_str).expanduser().resolve()
        if not target.is_dir():
            raise ValueError("La carpeta ya no existe.")
        allowed = (self._media_root(), self._backup_root())
        if not any(target == root or target.is_relative_to(root) for root in allowed):
            raise ValueError("Ruta fuera de las carpetas permitidas.")
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        return {"ok": True}

    def browse_folder(
        self, initial_dir: str = "", title: str = "Selecciona una carpeta"
    ) -> dict:
        chosen = pick_folder_dialog(initial_dir=initial_dir, title=title)
        return {"path": chosen}

    def get_jxr_overview(self, fmt: str = "png") -> dict:
        return {
            "media_dir": str(self._media_root()),
            "fmt": fmt,
            **scan_jxr_captures(self._media_root(), fmt=fmt),
        }

    def start_jxr_convert(self, payload: dict) -> dict:
        fmt = str(payload.get("fmt") or "png").lower()
        quality = int(payload.get("quality") or 92)
        game = str(payload.get("game") or "").strip() or None
        overwrite = bool(payload.get("overwrite", False))
        media_root = self._media_root()

        self._start_task(
            "jxr_convert", f"Convirtiendo capturas 4K HDR (.jxr) a {fmt.upper()}"
        )
        cancel_ev = threading.Event()
        self._job_cancel = cancel_ev

        def _on_prog(done: int, total: int, name: str) -> None:
            pct = (done / total * 100.0) if total else 100.0
            with self._lock:
                self.task.update(
                    {
                        "percent": round(pct, 1),
                        "completed": done,
                        "total": total,
                        "detail": name,
                    }
                )

        def _run() -> None:
            try:
                res = convert_jxr_batch(
                    media_root,
                    fmt=fmt,
                    quality=quality,
                    game_filter=game,
                    overwrite=overwrite,
                    cancel_event=cancel_ev,
                    on_progress=_on_prog,
                    on_log=self.log,
                )
                msg = (
                    f"Conversión lista: {res['converted']} convertidas a {fmt.upper()}, "
                    f"{res['skipped']} ya existían (en Capturas_Convertidas/)."
                )
                if res["errors"]:
                    msg += f" Avisos: {len(res['errors'])}."
                self.log(msg)
                self._finish_task(summary=msg)
            except Exception as exc:  # noqa: BLE001
                self.log(f"Error convirtiendo .jxr: {exc}", "error")
                self._finish_task(error=str(exc))
            finally:
                self._job_cancel = None

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    #
    def _on_lab_progress(self, ev: JobProgress) -> None:
        with self._lock:
            self.task.update(
                {
                    "percent": ev.percent,
                    "detail": ev.detail,
                }
            )

    def start_lab_decrypt(self, payload: dict) -> dict:
        key = str(payload.get("backup_key") or "")
        slot_name = str(payload.get("slot_name") or "").strip()
        bak_root = self._backup_root()
        target = next(
            (
                b
                for b in discover_local_backups(bak_root)
                if str(b.manifest_path) == key
            ),
            None,
        )
        if target is None:
            raise ValueError("Respaldo no encontrado.")

        client = self._jobs_client()
        self._start_task(
            "garlic_job", f"Descifrando {target.game_name} [{target.title_id}]"
        )
        cancel_ev = threading.Event()
        self._job_cancel = cancel_ev

        def _run() -> None:
            try:
                dirs = decrypt_backup_to_lab(
                    client,
                    target,
                    bak_root,
                    slot_names=[slot_name] if slot_name else None,
                    cancel_event=cancel_ev,
                    on_log=self.log,
                    on_progress=self._on_lab_progress,
                )
                msg = (
                    f"Descifrado completado ({len(dirs)} slot/s) en Backups_PS5/_Lab/."
                )
                self.log(msg)
                self._finish_task(summary=msg)
            except GarlicJobCancelled as exc:
                self.log(str(exc))
                self._finish_task(summary=str(exc))
            except Exception as exc:  # noqa: BLE001
                self.log(f"Error en Decrypt: {exc}", "error")
                self._finish_task(error=str(exc))
            finally:
                self._job_cancel = None

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    def start_lab_encrypt(self, payload: dict) -> dict:
        ws_key = str(payload.get("workspace_key") or "")
        account_hex = str(payload.get("account_id_hex") or "").strip()
        target_user_hex = str(payload.get("target_user_hex") or "").strip() or None
        target_user_name = str(payload.get("target_user_name") or "").strip() or None
        apply_to_backup = bool(payload.get("apply_to_backup", True))

        bak_root = self._backup_root()
        ws = next(
            (
                w
                for w in discover_lab_workspaces(bak_root)
                if str(w.workspace_dir) == ws_key
            ),
            None,
        )
        if ws is None:
            raise ValueError("Carpeta descifrada no encontrada.")

        client = self._jobs_client()
        keep_history = self._settings().keep_history
        self._start_task(
            "garlic_job", f"Cifrando {ws.meta.get('game_name', ws.workspace_dir.name)}"
        )
        cancel_ev = threading.Event()
        self._job_cancel = cancel_ev

        def _run() -> None:
            try:
                out_dir = encrypt_workspace(
                    client,
                    ws,
                    bak_root,
                    target_account_hex=account_hex,
                    target_user_hex=target_user_hex,
                    target_user_name=target_user_name,
                    apply_to_backup=apply_to_backup,
                    keep_history=keep_history,
                    cancel_event=cancel_ev,
                    on_log=self.log,
                    on_progress=self._on_lab_progress,
                )
                msg = (
                    f"Cifrado aplicado al respaldo y listo para Restaurar ({out_dir.name})."
                    if apply_to_backup
                    else f"Partida cifrada guardada en: {out_dir}"
                )
                self.log(msg)
                self._finish_task(summary=msg)
            except GarlicJobCancelled as exc:
                self.log(str(exc))
                self._finish_task(summary=str(exc))
            except Exception as exc:  # noqa: BLE001
                self.log(f"Error en Encrypt: {exc}", "error")
                self._finish_task(error=str(exc))
            finally:
                self._job_cancel = None

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    def start_lab_resign(self, payload: dict) -> dict:
        key = str(payload.get("backup_key") or "")
        account_hex = str(payload.get("account_id_hex") or "").strip()
        target_user_hex = str(payload.get("target_user_hex") or "").strip() or None
        target_user_name = str(payload.get("target_user_name") or "").strip() or None

        bak_root = self._backup_root()
        target = next(
            (
                b
                for b in discover_local_backups(bak_root)
                if str(b.manifest_path) == key
            ),
            None,
        )
        if target is None:
            raise ValueError("Respaldo no encontrado.")

        client = self._jobs_client()
        keep_history = self._settings().keep_history
        self._start_task(
            "garlic_job", f"Resignando {target.game_name} [{target.title_id}]"
        )
        cancel_ev = threading.Event()
        self._job_cancel = cancel_ev

        def _run() -> None:
            try:
                out_dir = resign_backup(
                    client,
                    target,
                    bak_root,
                    target_account_hex=account_hex,
                    target_user_hex=target_user_hex,
                    target_user_name=target_user_name,
                    keep_history=keep_history,
                    cancel_event=cancel_ev,
                    on_log=self.log,
                    on_progress=self._on_lab_progress,
                )
                msg = f"Resign completado en: {out_dir}"
                self.log(msg)
                self._finish_task(summary=msg)
            except GarlicJobCancelled as exc:
                self.log(str(exc))
                self._finish_task(summary=str(exc))
            except Exception as exc:  # noqa: BLE001
                self.log(f"Error en Resign: {exc}", "error")
                self._finish_task(error=str(exc))
            finally:
                self._job_cancel = None

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    def cancel_lab_job(self) -> dict:
        if self._job_cancel is not None:
            self._job_cancel.set()
            self.log("Solicitando cancelación del trabajo de GarlicSaves...")
        return {"ok": True}

    # ---- Descubrimiento, emparejamiento y sesión read-only ----

    def scan_consoles(self, manual_ip: str = "") -> list[dict]:
        attach_garlic_repo(self.garlic_dir)
        if manual_ip.strip():
            from poc.dt_discovery import discover_routes

            found = discover_routes([("", manual_ip.strip())], 3.0)
        else:
            found = discover_ps5_consoles(self.data_dir, self.garlic_dir)

        enriched: list[dict] = []
        for c in found:
            cid = str(c.get("hostId") or "").upper()
            has_prefix = bool(cid) and pairing_prefix_path(self.data_dir, cid).is_file()
            has_cache = (
                bool(cid) and console_cached_metadata(self.data_dir, cid).is_file()
            )
            ext_dbs = detect_existing_metadata_dbs(self.data_dir, cid) if cid else []
            enriched.append(
                {
                    "host": c.get("host", ""),
                    "hostId": cid,
                    "name": c.get("name", cid or c.get("host", "PS5")),
                    "firmware": c.get("firmware", ""),
                    "paired": has_prefix or has_cache,
                    "has_external_db": bool(ext_dbs),
                    "external_db": str(ext_dbs[0]) if ext_dbs else "",
                }
            )
        with self._lock:
            self.consoles = enriched
        self.log(f"Escaneo LAN finalizado: {len(enriched)} consola(s) encontrada(s).")
        return enriched

    def save_console_account_id(self, host_id: str, account_id: str) -> dict:
        dest = pairing_prefix_path(self.data_dir, host_id)
        save_account_id_as_prefix(account_id, dest)
        self.log(f"Identidad guardada (hash SHA-256) para {host_id}.")
        return {"ok": True}

    def start_pairing(self, console: dict) -> dict:
        self._start_task("pair", f"Emparejando {console.get('name', 'PS5')}")
        oracle_cfg = self._settings().to_oracle_config()

        def _run() -> None:
            try:
                attach_garlic_repo(self.garlic_dir)
                from poc.dt_pair import pair as run_pairing

                cid = str(console["hostId"]).upper()
                dest = pairing_prefix_path(self.data_dir, cid)
                with self._lock:
                    self.task["detail"] = (
                        "En tu PS5 ve a Transferencia de datos y selecciona GarlicTransfer Pairing"
                    )
                with GarlicOracleRelay(oracle_cfg, log=self.log) as relay:
                    run_pairing(
                        {
                            "ps5Ip": console["host"],
                            "hostId": cid,
                            "systemVersion": console["firmware"],
                            "oracleHost": relay.host,
                            "oraclePort": relay.port,
                            "prefixPath": str(dest),
                            "duration": 600,
                        }
                    )
                _remember_console(self.data_dir, console)
                msg = f"Consola {console.get('name')} emparejada correctamente."
                self.log(msg)
                self._finish_task(summary=msg)
            except Exception as exc:  # noqa: BLE001
                self.log(f"Error en emparejamiento: {exc}", "error")
                self._finish_task(error=str(exc))

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    def connect_console(self, console: dict) -> dict:
        if self.session is not None:
            raise RuntimeError("Ya existe una sesión activa. Desconecta primero.")
        if self._restore_stop is not None and not self._restore_stop.is_set():
            raise RuntimeError("Detén primero el servidor de restauración.")

        settings = self._settings()
        oracle_cfg = settings.to_oracle_config()
        cid = str(console.get("hostId") or "").upper()
        p_path = pairing_prefix_path(self.data_dir, cid) if cid else None
        prefix_path = p_path if (p_path and p_path.is_file()) else None

        prior_meta: Optional[Path] = None
        if prefix_path is None:
            dbs = detect_existing_metadata_dbs(self.data_dir, cid)
            if dbs:
                prior_meta = dbs[0]
            else:
                raise ValueError(
                    "Esta consola no está emparejada todavía. Usa 'Emparejar' o introduce tu PSN Account ID primero."
                )

        self._start_task(
            "connect", f"Conectando con {console.get('name', console['host'])}"
        )
        _remember_console(self.data_dir, console)

        def _run() -> None:
            sess: Optional[ReadOnlyMediaSession] = None
            try:
                work_dir = console_work_dir(self.data_dir, cid or "PS5")
                conn = ConnectionOptions(
                    ps5_ip=console["host"],
                    oracle_config=oracle_cfg,
                    prefix_path=prefix_path,
                    prior_metadata=prior_meta,
                    prefer_ipv6=settings.prefer_ipv6,
                    garlic_dir=self.garlic_dir,
                )

                def _on_power() -> None:
                    with self._lock:
                        self.task["power_prompt"] = True
                        self.task["detail"] = (
                            "Pulsa brevemente el botón de encendido de la PS5 hasta oír 1 pitido."
                        )
                    self.log(
                        "ACCIÓN REQUERIDA: Pulsa brevemente el botón de encendido de la PS5 (1 pitido)."
                    )

                sess = ReadOnlyMediaSession(
                    conn,
                    work_dir,
                    on_log=self.log,
                    on_power_prompt=_on_power,
                )
                sess.connect()
                assert sess.metadata_db_path is not None
                scatalog = load_save_catalog(sess.metadata_db_path, self.garlic_dir)
                with self._lock:
                    self.session = sess
                    self.save_catalog = scatalog
                    self.connected_console = {
                        "name": console.get("name", cid),
                        "host": sess.ps5_ip,
                        "hostId": sess.host_id or cid,
                        "firmware": console.get("firmware", ""),
                    }
                msg = (
                    f"Sesión solo lectura abierta con {self.connected_console['name']}."
                )
                self.log(msg)
                self._finish_task(summary=msg)
            except Exception as exc:  # noqa: BLE001
                if sess is not None:
                    try:
                        sess.close()
                    except Exception:
                        pass
                self.log(f"Error conectando: {exc}", "error")
                self._finish_task(error=str(exc))

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    def disconnect_console(self) -> dict:
        with self._lock:
            sess = self.session
            self.session = None
            self.save_catalog = None
            self.connected_console = None
        if sess is not None:
            self.log("Cerrando sesión limpiamente (DisconnectPS5 0x94)...")
            try:
                sess.close()
            except Exception as exc:  # noqa: BLE001
                self.log(f"Aviso cerrando sesión: {exc}", "error")
        return {"ok": True}

    # ---- Consultas de catálogos (Media, Saves, Auditoría) ----

    def get_media_overview(
        self,
        favorites_only: bool = False,
        include_sdr: bool = False,
        media_type: str = "all",
    ) -> dict:
        db = self._active_metadata_db()
        if db is None:
            return {"available": False, "games": [], "summary": {}}
        catalog = (
            self.session.catalog
            if (self.session is not None and self.session.catalog is not None)
            else load_media_catalog(db, self.garlic_dir)
        )
        out_root = self._media_root()
        flt = MediaFilter(
            media_type=media_type,
            include_sdr=include_sdr,
            favorites_only=favorites_only,
        )
        items = catalog.filter(flt)
        all_items = catalog.filter(MediaFilter(include_sdr=False))
        fav_items = catalog.filter(MediaFilter(include_sdr=False, favorites_only=True))

        tot_f, exist_f, pend_b, tot_b = count_local_status(items, out_root)
        by_tid: dict[str, list] = {}
        for it in items:
            by_tid.setdefault(it.title_id, []).append(it)

        games = []
        for g in catalog.group_by_game(items):
            g_tot, g_exist, g_pend_b, _ = count_local_status(
                by_tid.get(g["title_id"], []), out_root
            )
            games.append(
                {
                    **g,
                    "total_files": g_tot,
                    "existing_files": g_exist,
                    "pending_files": g_tot - g_exist,
                    "pending_bytes": g_pend_b,
                }
            )

        return {
            "available": True,
            "live": self.session is not None,
            "output_dir": str(out_root),
            "summary": {
                "total_files": tot_f,
                "existing_files": exist_f,
                "pending_files": tot_f - exist_f,
                "pending_bytes": pend_b,
                "total_bytes": tot_b,
                "favorites_count": len(fav_items),
                "all_count": len(all_items),
            },
            "games": games,
        }

    def get_saves_overview(self) -> dict:
        db = self._active_metadata_db()
        if db is None:
            return {"available": False, "entries": [], "users": [], "summary": {}}
        catalog = (
            self.save_catalog
            if self.save_catalog is not None
            else load_save_catalog(db, self.garlic_dir)
        )
        bak_root = self._backup_root()
        stats = count_local_saves_status(catalog.entries, bak_root)
        entries_out = []
        for e in catalog.entries:
            entries_out.append(
                {
                    "entry_id": e.entry_id,
                    "platform": e.platform,
                    "title_id": e.title_id,
                    "game_name": e.game_name,
                    "user_id_hex": e.user_id_hex,
                    "user_name": e.user_name,
                    "size": e.size,
                    "modified": (
                        e.modified_dt.strftime("%Y-%m-%d %H:%M")
                        if e.modified_dt
                        else "—"
                    ),
                    "status": classify_local_backup(e, bak_root),
                }
            )
        users_out = [
            {"user_id_hex": u.user_id_hex, "name": u.name}
            for u in sorted(catalog.users.values(), key=lambda x: x.name.lower())
        ]
        return {
            "available": True,
            "live": self.session is not None,
            "backup_dir": str(bak_root),
            "summary": stats,
            "users": users_out,
            "entries": entries_out,
        }

    def get_storage_audit(self) -> dict:
        db = self._active_metadata_db()
        if db is None:
            return {"available": False}
        audit = build_storage_audit(db, self.garlic_dir)
        return {
            "available": True,
            "live": self.session is not None,
            "source": str(db),
            "categories": audit.categories,
            "total_bytes": audit.total_bytes,
            "top_apps": audit.top_apps[:15],
            "saves_by_user": audit.saves_by_user,
            "media_summary": audit.media_summary,
        }

    # ---- Acciones de descarga / respaldo sobre la sesión abierta ----

    def start_media_download(self, payload: dict) -> dict:
        if self.session is None or self.session.catalog is None:
            raise RuntimeError("Conecta primero tu PS5 en la pestaña 'Conexión'.")
        games = payload.get("games") or None
        flt = MediaFilter(
            media_type=str(payload.get("media_type") or "all"),
            include_sdr=bool(payload.get("include_sdr", False)),
            favorites_only=bool(payload.get("favorites_only", False)),
            games=games,
        )
        overwrite = bool(payload.get("overwrite", False))
        selected = self.session.catalog.filter(flt)
        if not selected:
            raise ValueError("Ningún archivo multimedia coincide con esa selección.")

        out_root = self._media_root()
        self._start_task("media", f"Descargando multimedia ({len(selected)} archivos)")

        def _on_prog(ev: TransferProgress) -> None:
            pct = (
                (ev.stream_bytes_seen / ev.stream_bytes_total * 100.0)
                if ev.stream_bytes_total > 0
                else (
                    ev.selected_completed_files / ev.selected_total_files * 100.0
                    if ev.selected_total_files
                    else 100.0
                )
            )
            with self._lock:
                self.task.update(
                    {
                        "percent": round(min(100.0, pct), 1),
                        "completed": ev.selected_completed_files,
                        "total": ev.selected_total_files,
                        "speed_mbps": (
                            round(ev.bytes_per_second / (1024 * 1024), 1)
                            if ev.bytes_per_second
                            else 0.0
                        ),
                        "eta_seconds": ev.eta_seconds,
                        "detail": ev.item.filename if ev.item is not None else "",
                    }
                )

        def _run() -> None:
            try:
                assert self.session is not None
                report = self.session.stream_download_selected(
                    selected, out_root, overwrite=overwrite, on_progress=_on_prog
                )
                msg = (
                    f"Multimedia completada: {len(report.downloaded)} descargados, "
                    f"{len(report.skipped_existing)} omitidos ({report.elapsed_seconds:.1f}s)."
                )
                self.log(msg)
                self._finish_task(summary=msg)
            except Exception as exc:  # noqa: BLE001
                self.log(f"Error descargando multimedia: {exc}", "error")
                self._finish_task(error=str(exc))

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    def start_saves_backup(self, payload: dict) -> dict:
        if self.session is None or self.save_catalog is None:
            raise RuntimeError("Conecta primero tu PS5 en la pestaña 'Conexión'.")
        entry_ids = payload.get("entry_ids")
        force = bool(payload.get("force", False))
        if entry_ids:
            id_set = {int(x) for x in entry_ids}
            selected = [e for e in self.save_catalog.entries if e.entry_id in id_set]
        else:
            selected = list(self.save_catalog.entries)
        if not selected:
            raise ValueError("No hay partidas seleccionadas.")

        settings = self._settings()
        bak_root = self._backup_root()
        cid = self.session.host_id or (self.connected_console or {}).get("hostId", "")
        self._start_task(
            "saves", f"Respaldando partidas ({len(selected)} seleccionadas)"
        )

        def _on_prog(ev: SaveProgress) -> None:
            pct = (
                (ev.bytes_received / ev.bytes_total * 100.0)
                if ev.bytes_total > 0
                else (
                    ev.completed_entries / ev.total_entries * 100.0
                    if ev.total_entries
                    else 100.0
                )
            )
            with self._lock:
                self.task.update(
                    {
                        "percent": round(min(100.0, pct), 1),
                        "completed": ev.completed_entries,
                        "total": ev.total_entries,
                        "speed_mbps": (
                            round(ev.bytes_per_second / (1024 * 1024), 1)
                            if ev.bytes_per_second
                            else 0.0
                        ),
                        "eta_seconds": ev.eta_seconds,
                        "detail": ev.current_filename,
                    }
                )

        def _run() -> None:
            try:
                assert self.session is not None
                report = backup_saves_on_session(
                    self.session,
                    selected,
                    bak_root,
                    console_id=cid,
                    force=force,
                    keep_history=settings.keep_history,
                    on_log=self.log,
                    on_progress=_on_prog,
                )
                msg = (
                    f"Respaldo listo: {len(report.backed_up)} respaldadas, "
                    f"{len(report.skipped_unchanged)} sin cambios, "
                    f"{len(report.archived_previous)} archivadas en historial ({report.elapsed_seconds:.1f}s)."
                )
                self.log(msg)
                self._finish_task(summary=msg)
            except Exception as exc:  # noqa: BLE001
                self.log(f"Error respaldando partidas: {exc}", "error")
                self._finish_task(error=str(exc))

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    def start_profiles_backup(self) -> dict:
        if self.session is None:
            raise RuntimeError("Conecta primero tu PS5 en la pestaña 'Conexión'.")
        bak_root = self._backup_root()
        cid = self.session.host_id or (self.connected_console or {}).get("hostId", "")
        self._start_task("profiles", "Respaldando perfiles, avatares y registro 0xB5")

        def _run() -> None:
            try:
                assert self.session is not None
                report = backup_profiles_on_session(
                    self.session, bak_root, console_id=cid, on_log=self.log
                )
                msg = f"Perfiles respaldados: {report.files_saved} archivos ({report.elapsed_seconds:.1f}s)."
                self.log(msg)
                self._finish_task(summary=msg)
            except Exception as exc:  # noqa: BLE001
                self.log(f"Error respaldando perfiles: {exc}", "error")
                self._finish_task(error=str(exc))

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    # ---- Módulo aislado de Restauración ----

    def get_restore_overview(self, include_history: bool = False) -> dict:
        bak_root = self._backup_root()
        backups = discover_local_backups(bak_root, include_history=include_history)
        snapshots = load_console_snapshots(bak_root)
        return {
            "backup_dir": str(bak_root),
            "snapshots": [
                {
                    "console_id": s.console_id,
                    "users_count": len(s.users_by_hex),
                    "dir": str(s.snapshot_dir),
                }
                for s in snapshots
            ],
            "backups": [
                {
                    "index": idx,
                    "key": f"{b.manifest_path}::{b.archive_zip or 'current'}",
                    "platform": b.platform,
                    "title_id": b.title_id,
                    "game_name": b.game_name,
                    "user_id_hex": b.user_id_hex,
                    "user_name": b.user_name,
                    "version_label": b.version_label,
                    "size": b.expected_size,
                    "modified": (
                        b.modified_dt.strftime("%Y-%m-%d %H:%M")
                        if b.modified_dt
                        else "—"
                    ),
                }
                for idx, b in enumerate(backups)
            ],
        }

    def verify_all_backups(self, include_history: bool = False) -> dict:
        bak_root = self._backup_root()
        backups = discover_local_backups(bak_root, include_history=include_history)
        results = []
        ok_count = 0
        for b in backups:
            ok, errs = verify_backup_integrity(b)
            if ok:
                ok_count += 1
            results.append(
                {
                    "key": f"{b.manifest_path}::{b.archive_zip or 'current'}",
                    "game_name": b.game_name,
                    "title_id": b.title_id,
                    "version_label": b.version_label,
                    "ok": ok,
                    "errors": errs,
                }
            )
        self.log(
            f"Verificación SHA-256 completada: {ok_count}/{len(backups)} respaldos íntegros."
        )
        return {"total": len(backups), "ok_count": ok_count, "results": results}

    def start_verify_backups(self, include_history: bool = False) -> dict:
        with self._lock:
            if self._verify_state["running"]:
                return {"started": True, "already_running": True}
            self._verify_state = {
                "running": True,
                "done": 0,
                "total": 0,
                "ok_count": 0,
                "current": "Buscando respaldos...",
                "error": "",
                "results": [],
            }

        def _run() -> None:
            try:
                bak_root = self._backup_root()
                backups = discover_local_backups(bak_root, include_history=include_history)
                total = len(backups)
                self.log(f"Iniciando verificación SHA-256 de {total} respaldo(s)...")
                with self._lock:
                    self._verify_state["total"] = total

                ok_count = 0
                for idx, b in enumerate(backups, start=1):
                    with self._lock:
                        self._verify_state["current"] = f"{b.game_name} [{b.title_id}]"
                    ok, errs = verify_backup_integrity(b)
                    if ok:
                        ok_count += 1
                    item = {
                        "key": f"{b.manifest_path}::{b.archive_zip or 'current'}",
                        "game_name": b.game_name,
                        "title_id": b.title_id,
                        "version_label": b.version_label,
                        "ok": ok,
                        "errors": errs,
                    }
                    with self._lock:
                        self._verify_state["results"].append(item)
                        self._verify_state["done"] = idx
                        self._verify_state["ok_count"] = ok_count

                with self._lock:
                    self._verify_state["current"] = ""
                    self._verify_state["running"] = False
                self.log(
                    f"Verificación SHA-256 completada: {ok_count}/{total} respaldos íntegros."
                )
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._verify_state["error"] = str(exc)
                    self._verify_state["running"] = False
                self.log(f"Error verificando SHA-256: {exc}", "error")

        threading.Thread(target=_run, daemon=True).start()
        return {"started": True}

    def get_verify_status(self, since: int = 0) -> dict:
        with self._lock:
            all_res = self._verify_state["results"]
            start = max(0, int(since))
            return {
                "running": self._verify_state["running"],
                "done": self._verify_state["done"],
                "total": self._verify_state["total"],
                "ok_count": self._verify_state["ok_count"],
                "current": self._verify_state["current"],
                "error": self._verify_state["error"],
                "results": list(all_res[start:]),
                "next_index": len(all_res),
            }


    def start_restore(self, payload: dict) -> dict:
        if self.session is not None:
            raise RuntimeError(
                "Desconecta primero la sesión de solo lectura antes de iniciar una restauración."
            )
        if str(payload.get("confirm") or "").strip() != "RESTAURAR":
            raise ValueError(
                "Debes escribir exactamente RESTAURAR para habilitar el servidor."
            )

        include_history = bool(payload.get("include_history", False))
        selected_keys = set(payload.get("keys") or [])
        console_id = str(payload.get("console_id") or "")
        display_name = (
            str(payload.get("display_name") or DEFAULT_DISPLAY_NAME).strip()
            or DEFAULT_DISPLAY_NAME
        )

        bak_root = self._backup_root()
        all_backups = discover_local_backups(bak_root, include_history=include_history)
        selected = [
            b
            for b in all_backups
            if f"{b.manifest_path}::{b.archive_zip or 'current'}" in selected_keys
        ]
        if not selected:
            raise ValueError("Selecciona al menos una partida respaldada.")

        snapshots = load_console_snapshots(bak_root)
        snap = next(
            (s for s in snapshots if s.console_id == console_id),
            snapshots[0] if snapshots else None,
        )
        if snap is None:
            raise ValueError(
                "No existe ningún snapshot en Backups_PS5/_Consola/. Respalda primero tus perfiles."
            )

        oracle_cfg = self._settings().to_oracle_config()
        self._start_task("restore", f"Servidor de restauración '{display_name}'")
        stop_ev = threading.Event()
        self._restore_stop = stop_ev

        def _run() -> None:
            staging = None
            try:
                with self._lock:
                    self.task["detail"] = (
                        "Verificando SHA-256 y preparando staging limpio..."
                    )
                staging = build_restore_staging(
                    selected, snap, garlic_dir=self.garlic_dir, on_log=self.log
                )
                with self._lock:
                    self.task["detail"] = (
                        f"Esperando a tu PS5: selecciona '{display_name}' en Transferencia de datos"
                    )
                completed = run_restore_server(
                    staging,
                    oracle_cfg,
                    display_name=display_name,
                    system_version=DEFAULT_SYSTEM_VERSION,
                    garlic_dir=self.garlic_dir,
                    on_log=self.log,
                    stop_event=stop_ev,
                )
                msg = (
                    "Restauración confirmada por la PS5 (cmd=0xb3)."
                    if completed
                    else "Servidor de restauración detenido."
                )
                self.log(msg)
                self._finish_task(summary=msg)
            except Exception as exc:  # noqa: BLE001
                self.log(f"Error en restauración: {exc}", "error")
                self._finish_task(error=str(exc))
            finally:
                self._restore_stop = None
                if staging is not None:
                    staging.cleanup()

        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True}

    def stop_restore(self) -> dict:
        if self._restore_stop is not None:
            self._restore_stop.set()
            self.log("Deteniendo servidor de restauración...")
        return {"ok": True}

    def shutdown(self) -> None:
        if self._job_cancel is not None:
            self._job_cancel.set()

        if self._restore_stop is not None:
            self._restore_stop.set()
        self.disconnect_console()


# ---------------------------------------------------------------------------
# Carga de recursos estáticos de la interfaz (compatible con PyInstaller)
# ---------------------------------------------------------------------------


def _web_assets_dir() -> Path:
    if is_compiled_app():
        bundled = app_bundle_dir() / "ps5_media_extractor" / "web"
        if bundled.is_dir():
            return bundled
    return Path(__file__).resolve().parent / "web"


# ---------------------------------------------------------------------------
# Servidor HTTP local (127.0.0.1 + token CSRF + cierre automático)
# ---------------------------------------------------------------------------


class _LocalHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _LifecycleState:
    def __init__(self, on_shutdown: Any) -> None:
        self._lock = threading.Lock()
        self.last_seen = time.monotonic()
        self.closed_at: Optional[float] = None
        self.stopping = False
        self._on_shutdown = on_shutdown

    def touch(self) -> None:
        with self._lock:
            self.last_seen = time.monotonic()
            self.closed_at = None

    def mark_client_closed(self) -> None:
        with self._lock:
            if self.closed_at is None:
                self.closed_at = time.monotonic()

    def should_auto_exit(self, grace_seconds: float) -> bool:
        with self._lock:
            if self.stopping or self.closed_at is None:
                return False
            return (time.monotonic() - self.closed_at) >= grace_seconds

    def trigger_shutdown(self, delay: float = 0.0) -> None:
        with self._lock:
            if self.stopping:
                return
            self.stopping = True
        if delay > 0:
            threading.Timer(delay, self._on_shutdown).start()
        else:
            threading.Thread(target=self._on_shutdown, daemon=True).start()


def make_handler(controller: SuiteController, token: str, lifecycle: _LifecycleState):
    web_dir = _web_assets_dir()
    index_src = (web_dir / "index.html").read_text(encoding="utf-8")
    rendered_html = (
        index_src.replace("__SESSION_TOKEN__", token)
        .replace("__APP_VERSION__", __version__)
        .encode("utf-8")
    )
    static_files: dict[str, tuple[str, bytes]] = {
        "/static/styles.css": (
            "text/css; charset=utf-8",
            (web_dir / "styles.css").read_bytes(),
        ),
        "/static/app.js": (
            "application/javascript; charset=utf-8",
            (web_dir / "app.js").read_bytes(),
        ),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_raw(
            self, payload: bytes, content_type: str, status: int = HTTPStatus.OK
        ) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return

        def _send_json(self, payload: dict, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_raw(raw, "application/json; charset=utf-8", status=status)

        def _check_token(self) -> bool:
            return self.headers.get("X-PS5-Token", "") == token

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 2 * 1024 * 1024))
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                lifecycle.touch()
                self._send_raw(rendered_html, "text/html; charset=utf-8")
                return

            if path in static_files:
                ctype, payload = static_files[path]
                self._send_raw(payload, ctype)
                return

            if not self._check_token():
                self._send_json(
                    {"error": "Token de sesión inválido."}, HTTPStatus.FORBIDDEN
                )
                return

            lifecycle.touch()
            try:
                if path == "/api/state":
                    self._send_json(controller.get_state())
                elif path == "/api/media":
                    fav = qs.get("favorites", ["0"])[0] == "1"
                    sdr = qs.get("sdr", ["0"])[0] == "1"
                    mt = qs.get("type", ["all"])[0]
                    self._send_json(controller.get_media_overview(fav, sdr, mt))
                elif path == "/api/saves":
                    self._send_json(controller.get_saves_overview())
                elif path == "/api/audit":
                    self._send_json(controller.get_storage_audit())
                elif path == "/api/restore/overview":
                    hist = qs.get("history", ["0"])[0] == "1"
                    self._send_json(controller.get_restore_overview(hist))
                elif path == "/api/restore/verify":
                    try:
                        since = int(qs.get("since", ["0"])[0] or "0")
                    except ValueError:
                        since = 0
                    self._send_json(controller.get_verify_status(since=since))

                elif path == "/api/garlic/status":
                    force = qs.get("force", ["0"])[0] == "1"
                    self._send_json(controller.get_garlic_status(force=force))
                elif path == "/api/lab/overview":
                    self._send_json(controller.get_lab_overview())
                elif path == "/api/media/jxr":
                    fmt = qs.get("fmt", ["png"])[0]
                    self._send_json(controller.get_jxr_overview(fmt))

                else:
                    self._send_json(
                        {"error": "Ruta no encontrada."}, HTTPStatus.NOT_FOUND
                    )
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        def do_POST(self) -> None:
            if not self._check_token():
                self._send_json(
                    {"error": "Token de sesión inválido."}, HTTPStatus.FORBIDDEN
                )
                return

            path = urllib.parse.urlparse(self.path).path
            if path == "/api/client-closed":
                lifecycle.mark_client_closed()
                self._send_json({"ok": True})
                return

            if path == "/api/shutdown":
                self._send_json({"ok": True})
                lifecycle.trigger_shutdown(delay=0.15)
                return

            lifecycle.touch()
            try:
                body = self._read_json()
                if path == "/api/scan":
                    self._send_json(
                        {
                            "consoles": controller.scan_consoles(
                                str(body.get("manual_ip") or "")
                            )
                        }
                    )
                elif path == "/api/pair":
                    self._send_json(controller.start_pairing(body["console"]))
                elif path == "/api/account-id":
                    self._send_json(
                        controller.save_console_account_id(
                            str(body["host_id"]), str(body["account_id"])
                        )
                    )
                elif path == "/api/connect":
                    self._send_json(controller.connect_console(body["console"]))
                elif path == "/api/disconnect":
                    self._send_json(controller.disconnect_console())
                elif path == "/api/media/download":
                    self._send_json(controller.start_media_download(body))
                elif path == "/api/saves/backup":
                    self._send_json(controller.start_saves_backup(body))
                elif path == "/api/profiles/backup":
                    self._send_json(controller.start_profiles_backup())
                elif path == "/api/restore/verify":
                    self._send_json(
                        controller.start_verify_backups(
                            bool(body.get("include_history", False))
                        )
                    )

                elif path == "/api/restore/start":
                    self._send_json(controller.start_restore(body))
                elif path == "/api/restore/stop":
                    self._send_json(controller.stop_restore())
                elif path == "/api/settings":
                    self._send_json(controller.update_settings(body))
                elif path == "/api/settings/import":
                    self._send_json(
                        controller.import_external_config(str(body["path"]))
                    )
                elif path == "/api/settings/device-auth":
                    self._send_json(
                        controller.start_device_auth(
                            str(body.get("server_url") or DEFAULT_SERVER_URL)
                        )
                    )
                elif path == "/api/garlic/logout":
                    self._send_json(controller.logout_garlicsaves())

                elif path == "/api/lab/decrypt":
                    self._send_json(controller.start_lab_decrypt(body))
                elif path == "/api/lab/encrypt":
                    self._send_json(controller.start_lab_encrypt(body))
                elif path == "/api/lab/resign":
                    self._send_json(controller.start_lab_resign(body))
                elif path == "/api/lab/cancel":
                    self._send_json(controller.cancel_lab_job())
                elif path == "/api/open-folder":
                    self._send_json(
                        controller.open_allowed_folder(str(body.get("path") or ""))
                    )

                elif path == "/api/browse-folder":
                    self._send_json(
                        controller.browse_folder(
                            str(body.get("initial_dir") or ""),
                            str(body.get("title") or "Selecciona una carpeta"),
                        )
                    )
                elif path == "/api/media/convert-jxr":
                    self._send_json(controller.start_jxr_convert(body))

                else:
                    self._send_json(
                        {"error": "Ruta no encontrada."}, HTTPStatus.NOT_FOUND
                    )
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    return Handler


def launch_web_ui(
    *,
    data_dir: Path = DEFAULT_DATA_DIR,
    garlic_dir: Optional[Path] = None,
    port: int = 0,
    open_browser: bool = True,
    auto_exit: bool = True,
    close_grace_seconds: float = 5.0,
) -> int:
    controller = SuiteController(data_dir=data_dir, garlic_dir=garlic_dir)
    token = secrets.token_urlsafe(24)
    server_box: list[Optional[_LocalHTTPServer]] = [None]

    def _stop_server() -> None:
        srv = server_box[0]
        if srv is not None:
            srv.shutdown()

    lifecycle = _LifecycleState(_stop_server)
    server = _LocalHTTPServer(
        ("127.0.0.1", port), make_handler(controller, token, lifecycle)
    )
    server_box[0] = server
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"

    def _watchdog() -> None:
        while not lifecycle.stopping:
            time.sleep(0.5)
            if not auto_exit:
                continue
            if lifecycle.should_auto_exit(close_grace_seconds):
                st = controller.get_state()
                if st["task"]["busy"] or st["restore_active"]:
                    continue
                print(
                    "\n[gui] Pestaña cerrada; cerrando servidor limpiamente...",
                    flush=True,
                )
                lifecycle.trigger_shutdown()
                return

    atexit.register(controller.shutdown)
    threading.Thread(target=_watchdog, daemon=True).start()

    print("============================================================")
    print("  PS5 DirectLAN — Interfaz Web Local activa")
    print(f"  Abre en tu navegador: {url}")
    if auto_exit:
        print("  Se cerrará automáticamente al cerrar la pestaña (o con 'Cerrar App').")
    else:
        print("  Pulsa Ctrl+C en esta ventana para cerrar limpiamente.")
    print("============================================================", flush=True)

    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[gui] Interrumpido por el usuario; cerrando...", flush=True)
    finally:
        lifecycle.stopping = True
        server.server_close()
        controller.shutdown()
        print("[gui] PS5 DirectLAN finalizada.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(launch_web_ui())
