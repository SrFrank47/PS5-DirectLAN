#!/usr/bin/env python3
"""
Paso 3 (Suite Completa): Módulo de Restauración Aislado de Partidas Guardadas (PS5/PS4).

AISLADO del núcleo 100 % solo lectura (media_transfer.py / save_backup.py):
  - Valida integridad SHA-256 de cada archivo contra .ps5backup.json antes de preparar el envío.
  - Soporta restaurar la copia actual o cualquier versión previa de _Historial/*.zip.
  - Construye un staging temporal limpio (metadata.db + manifest.json + user-registry.json + assets)
    reutilizando las primitivas verificadas de GarlicTransfer (dt_console_upload / dt_source).
  - Exige confirmación explícita (escribir 'RESTAURAR') antes de abrir puertos LAN.

GPL-3.0-or-later
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
import threading
from . import is_compiled_app
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Optional

from .app_config import DEFAULT_BACKUP_DIR, DEFAULT_DATA_DIR, load_app_settings
from .media_transfer import attach_garlic_repo
from .oracle_relay import GarlicOracleRelay, OracleConfig, load_oracle_config
from .save_backup import BACKUP_MANIFEST_NAME, HISTORY_DIR_NAME

DEFAULT_DISPLAY_NAME = "PS5DirectLAN"
DEFAULT_SYSTEM_VERSION = "14200007"
CONSOLE_ID_RE = re.compile(r"^[0-9A-Fa-f]{12}$")
TITLE_RE = re.compile(r"^(?:PPSA|CUSA)[0-9]{5}$")
ACCOUNT_HEX_RE = re.compile(r"^[0-9a-fA-F]{16}$")


def _extract_user_account_hex(urow: dict) -> Optional[str]:
    """Extrae el PSN Account ID de 16 dígitos hexadecimales de una fila de user_info_tbl."""
    uuid_val = urow.get("uuid")
    if (
        isinstance(uuid_val, str)
        and ACCOUNT_HEX_RE.fullmatch(uuid_val)
        and int(uuid_val, 16)
    ):
        return uuid_val.lower()
    raw_acc = urow.get("account_id")
    if raw_acc is not None:
        try:
            num = int(raw_acc)
            if num < 0:
                num += 1 << 64
            if 0 < num < (1 << 64):
                return f"{num:016x}"
        except (TypeError, ValueError):
            pass
    return None


# ---------------------------------------------------------------------------
# Modelos de datos (desacoplados de la UI)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LocalSaveBackup:
    backup_dir: Path
    manifest_path: Path
    archive_zip: Optional[
        Path
    ]  # None = copia actual en carpeta; Path = versión en _Historial/
    version_label: str  # "Actual" o timestamp del .zip
    user_id_hex: str
    user_name: str
    account_id_hex: Optional[str]
    title_id: str
    game_name: str
    save_type: str  # 'savedata_prospero' | 'savedata'
    platform: str  # 'PS5' | 'PS4'
    source_path: str
    expected_size: int
    last_modified_time: int
    backed_up_at: str
    files: tuple[dict, ...]

    @property
    def modified_dt(self) -> Optional[datetime]:
        if 0 < self.last_modified_time < (1 << 33):
            return datetime.fromtimestamp(self.last_modified_time)
        return None


@dataclass(frozen=True)
class ConsoleSnapshot:
    console_id: str
    snapshot_dir: Path
    metadata_db: Path
    user_registry_path: Optional[Path]
    device_info: list[dict]
    users_by_hex: dict[str, dict]
    registry: dict[str, dict[str, str]]


@dataclass
class RestoreStaging:
    staging_dir: Path
    metadata_db: Path
    manifest_json: Path
    user_registry_json: Path
    assets_dir: Path
    log_file: Path
    target_user_hex: str
    target_user_name: str
    backups: list[LocalSaveBackup] = field(default_factory=list)

    def cleanup(self) -> None:
        shutil.rmtree(self.staging_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Descubrimiento y verificación SHA-256 de respaldos locales
# ---------------------------------------------------------------------------


def _parse_manifest_dict(
    data: dict,
    backup_dir: Path,
    manifest_path: Path,
    archive_zip: Optional[Path],
    version_label: str,
) -> Optional[LocalSaveBackup]:
    files = data.get("files")
    if not isinstance(files, list) or not files:
        return None
    title_id = str(data.get("title_id") or "").upper()
    save_type = str(data.get("save_type") or "")
    user_hex = str(data.get("user_id") or "").lower()
    if not TITLE_RE.fullmatch(title_id) or save_type not in (
        "savedata",
        "savedata_prospero",
    ):
        return None
    if not re.fullmatch(r"[0-9a-f]{8}", user_hex):
        return None
    return LocalSaveBackup(
        backup_dir=backup_dir,
        manifest_path=manifest_path,
        archive_zip=archive_zip,
        version_label=version_label,
        user_id_hex=user_hex,
        user_name=str(data.get("user_name") or user_hex),
        account_id_hex=(
            str(data.get("account_id")).lower() if data.get("account_id") else None
        ),
        title_id=title_id,
        game_name=str(data.get("game_name") or title_id),
        save_type=save_type,
        platform=str(
            data.get("platform")
            or ("PS5" if save_type == "savedata_prospero" else "PS4")
        ),
        source_path=str(
            data.get("source_path") or f"/user/home/{user_hex}/{save_type}/{title_id}/"
        ),
        expected_size=int(
            data.get("expected_size") or sum(int(f.get("size", 0)) for f in files)
        ),
        last_modified_time=int(data.get("last_modified_time") or 0),
        backed_up_at=str(data.get("backed_up_at") or ""),
        files=tuple(files),
    )


def discover_local_backups(
    backup_root: Path,
    *,
    include_history: bool = False,
) -> list[LocalSaveBackup]:
    """Escanea Backups_PS5/ buscando copias válidas con .ps5backup.json (y opcionalmente _Historial/*.zip)."""
    root = Path(backup_root).expanduser().resolve()
    if not root.is_dir():
        return []

    found: list[LocalSaveBackup] = []
    for manifest_path in sorted(root.rglob(BACKUP_MANIFEST_NAME)):
        if "_Consola" in manifest_path.parts or HISTORY_DIR_NAME in manifest_path.parts:
            continue
        backup_dir = manifest_path.parent
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict):
            item = _parse_manifest_dict(raw, backup_dir, manifest_path, None, "Actual")
            if item is not None:
                found.append(item)

        if include_history:
            hist_dir = backup_dir / HISTORY_DIR_NAME
            if hist_dir.is_dir():
                for zpath in sorted(hist_dir.glob("backup_*.zip"), reverse=True):
                    try:
                        with zipfile.ZipFile(zpath, "r") as zf:
                            zraw = json.loads(
                                zf.read(BACKUP_MANIFEST_NAME).decode("utf-8")
                            )
                    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
                        continue
                    if isinstance(zraw, dict):
                        label = zpath.stem.removeprefix("backup_")
                        hitem = _parse_manifest_dict(
                            zraw, backup_dir, manifest_path, zpath, f"Historial {label}"
                        )
                        if hitem is not None:
                            found.append(hitem)

    found.sort(
        key=lambda b: (
            0 if b.archive_zip is None else 1,
            -b.last_modified_time,
            b.game_name.lower(),
            b.user_name.lower(),
        )
    )
    return found


def _sha256_stream(stream) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = stream.read(1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
        total += len(chunk)
    return total, digest.hexdigest()


def verify_backup_integrity(backup: LocalSaveBackup) -> tuple[bool, list[str]]:
    """Verifica tamaño exacto y SHA-256 de todos los archivos del respaldo (carpeta o .zip)."""
    errors: list[str] = []
    if not backup.files:
        return False, ["El manifiesto no contiene archivos."]

    if backup.archive_zip is not None:
        if not backup.archive_zip.is_file():
            return False, [f"No existe el archivo histórico: {backup.archive_zip}"]
        try:
            with zipfile.ZipFile(backup.archive_zip, "r") as zf:
                for item in backup.files:
                    rel = PurePosixPath(
                        str(item.get("relative_file") or item.get("file") or "")
                    ).as_posix()
                    expected_size = int(item.get("size", -1))
                    expected_sha = str(item.get("sha256") or "").lower()
                    try:
                        with zf.open(rel, "r") as member:
                            actual_size, actual_sha = _sha256_stream(member)
                    except KeyError:
                        errors.append(f"Falta en ZIP: {rel}")
                        continue
                    if actual_size != expected_size:
                        errors.append(
                            f"Tamaño inválido en {rel}: {actual_size} != {expected_size}"
                        )
                    elif expected_sha and actual_sha != expected_sha:
                        errors.append(f"SHA-256 corrupto en {rel}")
        except (OSError, zipfile.BadZipFile) as exc:
            errors.append(f"Archivo ZIP ilegible: {exc}")
        return len(errors) == 0, errors

    for item in backup.files:
        rel = str(item.get("relative_file") or item.get("file") or "")
        expected_size = int(item.get("size", -1))
        expected_sha = str(item.get("sha256") or "").lower()
        fpath = backup.backup_dir / Path(rel)
        if not fpath.is_file():
            errors.append(f"Archivo faltante: {rel}")
            continue
        with fpath.open("rb") as handle:
            actual_size, actual_sha = _sha256_stream(handle)
        if actual_size != expected_size:
            errors.append(f"Tamaño inválido en {rel}: {actual_size} != {expected_size}")
        elif expected_sha and actual_sha != expected_sha:
            errors.append(f"SHA-256 corrupto en {rel}")

    return len(errors) == 0, errors


# ---------------------------------------------------------------------------
# Lectura de perfiles/snapshots de consola (_Consola/<ConsoleID>/)
# ---------------------------------------------------------------------------


def load_console_snapshots(backup_root: Path) -> list[ConsoleSnapshot]:
    consoles_dir = Path(backup_root).expanduser().resolve() / "_Consola"
    if not consoles_dir.is_dir():
        return []

    snapshots: list[ConsoleSnapshot] = []
    for child in sorted(consoles_dir.iterdir()):
        if not child.is_dir():
            continue
        meta_db = child / "metadata.db"
        if not meta_db.is_file():
            continue
        reg_path = child / "user-registry.json"
        registry: dict[str, dict[str, str]] = {}
        if reg_path.is_file():
            try:
                raw_reg = json.loads(reg_path.read_text(encoding="utf-8"))
                if isinstance(raw_reg, dict):
                    registry = raw_reg
            except (OSError, ValueError):
                pass

        try:
            with closing(
                sqlite3.connect(f"{meta_db.as_uri()}?mode=ro", uri=True)
            ) as db:
                db.row_factory = sqlite3.Row
                device_info = [
                    dict(r)
                    for r in db.execute("SELECT * FROM device_info_tbl").fetchall()
                ]
                users_by_hex: dict[str, dict] = {}
                for urow in db.execute("SELECT * FROM user_info_tbl").fetchall():
                    udict = dict(urow)
                    uid_hex = f"{int(udict['user_id']):08x}"
                    users_by_hex[uid_hex] = udict
        except sqlite3.Error:
            continue

        if not device_info or not users_by_hex:
            continue

        snapshots.append(
            ConsoleSnapshot(
                console_id=child.name,
                snapshot_dir=child,
                metadata_db=meta_db,
                user_registry_path=reg_path if reg_path.is_file() else None,
                device_info=device_info,
                users_by_hex=users_by_hex,
                registry=registry,
            )
        )

    # Priorizar IDs reales de 12 hex más recientes sobre carpetas genéricas ('PS5')
    snapshots.sort(
        key=lambda s: (
            0 if CONSOLE_ID_RE.fullmatch(s.console_id) else 1,
            -s.metadata_db.stat().st_mtime,
        )
    )
    return snapshots


# ---------------------------------------------------------------------------
# Construcción de staging limpio para dt_source.py (sin tocar backups originales)
# ---------------------------------------------------------------------------


def _relative_suffix_from_source(backup: LocalSaveBackup, file_item: dict) -> str:
    prefix = backup.source_path.rstrip("/") + "/"
    raw_path = str(file_item.get("path") or "")
    if raw_path.startswith(prefix):
        return raw_path[len(prefix) :]
    return str(file_item.get("relative_file") or file_item.get("file") or "")


def build_restore_staging(
    backups: list[LocalSaveBackup],
    snapshot: ConsoleSnapshot,
    *,
    garlic_dir: Optional[Path] = None,
    on_log: Optional[Callable[[str], None]] = None,
) -> RestoreStaging:
    """
    Verifica SHA-256 de todos los respaldos elegidos y crea una carpeta temporal
    lista para servir mediante dt_source.py (metadata.db + manifest.json +
    user-registry.json + assets/).
    """
    log = on_log or (lambda msg: None)
    if not backups:
        raise ValueError("Debes seleccionar al menos una partida para restaurar.")

    attach_garlic_repo(garlic_dir)
    from poc.dt_console_upload import file_header, insert_profile, save_suffix
    from poc.dt_layout import payload_directory
    from poc.dt_metadata import TEMPLATE, backup_size
    from poc.dt_storage import require_ps4_companions

    # 1. Validar que todas las partidas pertenecen a la misma cuenta PSN
    #    y resolver el perfil destino en el snapshot (soporta remapeo tras formateo/otra PS5)
    identities_in_batch = {(b.account_id_hex or b.user_id_hex).lower() for b in backups}
    if len(identities_in_batch) != 1:
        raise ValueError(
            "Por seguridad, selecciona partidas de una sola cuenta PSN por cada sesión de restauración."
        )

    orig_user_hex = backups[0].user_id_hex.lower()
    orig_account = (backups[0].account_id_hex or "").lower() or None

    target_user_hex: Optional[str] = None
    user_row: Optional[dict] = None

    if orig_account:
        matching_users = [
            (uid_hex, urow)
            for uid_hex, urow in snapshot.users_by_hex.items()
            if _extract_user_account_hex(urow) == orig_account
        ]
        if not matching_users:
            raise ValueError(
                f"Ningún perfil en el snapshot ({snapshot.console_id}) pertenece a la cuenta PSN {orig_account}. "
                "Inicia sesión con esa cuenta en la PS5 y actualiza el respaldo de perfiles, "
                "o resigna primero la partida en la pestaña GarlicSaves."
            )
        exact = next(
            ((uid, row) for uid, row in matching_users if uid == orig_user_hex), None
        )
        target_user_hex, user_row = exact if exact is not None else matching_users[0]
        if target_user_hex != orig_user_hex:
            dest_name = str(
                user_row.get("user_name")
                or user_row.get("online_id")
                or target_user_hex
            )
            log(
                f"Perfil remapeado automáticamente por PSN Account ID ({orig_account}): "
                f"{orig_user_hex} -> {target_user_hex} ({dest_name})"
            )
    else:
        target_user_hex = orig_user_hex
        user_row = snapshot.users_by_hex.get(target_user_hex)
        if user_row is None:
            raise ValueError(
                f"El snapshot de consola ({snapshot.console_id}) no contiene el perfil del usuario {target_user_hex}. "
                "Ejecuta primero el respaldo de perfiles desde el Hub."
            )

    # 2. Evitar duplicados de un mismo juego/plataforma en la misma tanda
    seen_games: set[tuple[str, str]] = set()
    for b in backups:
        key = (b.save_type, b.title_id)
        if key in seen_games:
            raise ValueError(
                f"Seleccionaste más de una copia de {b.game_name} ({b.title_id} / {b.platform}). "
                "Elige solo una versión por juego."
            )
        seen_games.add(key)

    # 3. Verificación SHA-256 estricta de cada respaldo ANTES de crear staging
    for b in backups:
        log(
            f"Verificando integridad SHA-256: {b.game_name} [{b.title_id}] ({b.version_label})..."
        )
        ok, errs = verify_backup_integrity(b)
        if not ok:
            detail = "; ".join(errs[:5])
            raise ValueError(
                f"Integridad fallida en {b.game_name} [{b.title_id}]: {detail}"
            )

    staging_dir = Path(tempfile.mkdtemp(prefix="ps5_restore_staging_")).resolve()
    assets_dir = staging_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    meta_out = staging_dir / "metadata.db"
    manifest_out = staging_dir / "manifest.json"
    reg_out = staging_dir / "user-registry.json"
    log_file = staging_dir / "dt_source.log"

    try:
        upload_entries: dict[str, dict] = {}
        by_title: dict[str, list[tuple[int, str, list[dict]]]] = {}

        for idx, b in enumerate(backups):
            entry_id = 0x10000 + idx
            prefix = f"/user/home/{target_user_hex}/{b.save_type}/{b.title_id}/"
            staged_files: list[dict] = []
            companion_check_list: list[tuple[Path, str]] = []

            zf_handle = (
                zipfile.ZipFile(b.archive_zip, "r")
                if b.archive_zip is not None
                else None
            )
            try:
                for item in b.files:
                    rel_local = str(item.get("relative_file") or item.get("file") or "")
                    suffix = save_suffix(_relative_suffix_from_source(b, item))
                    full_ps5_path = prefix + suffix
                    dest_file = (
                        payload_directory(assets_dir, entry_id, full_ps5_path)
                        / PurePosixPath(suffix).name
                    )
                    dest_file.parent.mkdir(parents=True, exist_ok=True)

                    if zf_handle is not None:
                        zname = PurePosixPath(rel_local).as_posix()
                        with zf_handle.open(zname, "r") as src_s, dest_file.open(
                            "wb"
                        ) as dst_s:
                            shutil.copyfileobj(src_s, dst_s, length=1024 * 1024)
                        mtime_val = float(b.last_modified_time or time.time())
                    else:
                        src_file = (b.backup_dir / Path(rel_local)).resolve(strict=True)
                        shutil.copyfile(src_file, dest_file)
                        mtime_val = src_file.stat().st_mtime

                    # Recalcular SHA-256 sobre el archivo ya copiado en staging
                    with dest_file.open("rb") as verify_s:
                        actual_size, actual_sha = _sha256_stream(verify_s)

                    expected_sha = str(item.get("sha256") or "").lower()
                    if actual_size != int(item["size"]) or (
                        expected_sha and actual_sha != expected_sha
                    ):
                        raise IOError(f"Error al copiar a staging: {dest_file.name}")

                    companion_check_list.append((dest_file, suffix))
                    staged_files.append(
                        {
                            "file": PurePosixPath(suffix).name,
                            "path": full_ps5_path,
                            "size": actual_size,
                            "sha256": actual_sha,
                            "header": file_header(
                                entry_id, full_ps5_path, actual_size, mtime_val
                            ),
                        }
                    )
            finally:
                if zf_handle is not None:
                    zf_handle.close()

            # Validación obligatoria de pares PS4 (.bin + imagen) igual que dt_console_upload.py
            require_ps4_companions(companion_check_list, b.save_type)

            final_hdr = bytearray(1304)
            struct.pack_into("<II", final_hdr, 0, 0x35504647, entry_id)
            final_hdr[274] = 1
            upload_entries[str(entry_id)] = {
                "files": staged_files,
                "final_header": final_hdr.hex(),
            }
            by_title.setdefault(b.title_id, []).append((entry_id, prefix, staged_files))

        # Generar metadata.db limpio desde la plantilla oficial de GarlicTransfer
        shutil.copyfile(TEMPLATE, meta_out)
        with closing(sqlite3.connect(meta_out)) as db, db:
            for table in (
                "dir_entry_info_tbl",
                "device_info_tbl",
                "user_info_tbl",
                "users_savedata_tbl",
                "app_info_tbl",
                "app_service_ac_tbl",
                "app_service_fgc_tbl",
                "capture_info_tbl",
            ):
                db.execute(f'DELETE FROM "{table}"')

            for dev_row in snapshot.device_info:
                insert_profile(db, "device_info_tbl", dev_row)

            user_insert = dict(user_row)
            user_insert.update(
                npenv="np",
                online_user=1,
                target_owner=1,
                target_user_id=0,
                savedata_auto_upload=1,
                savedata_auto_sync=1,
            )
            insert_profile(db, "user_info_tbl", user_insert)

            now_ts = int(time.time())
            for tid, entries_for_title in by_title.items():
                all_files = [f for _, _, flist in entries_for_title for f in flist]
                total_size = sum(int(f["size"]) for f in all_files)
                db.execute(
                    "INSERT INTO users_savedata_tbl VALUES (?, ?, ?, ?, ?, 1, 1, 0, ?)",
                    (
                        int(target_user_hex, 16),
                        tid,
                        tid,
                        total_size,
                        backup_size(all_files),
                        now_ts,
                    ),
                )
                for entry_id, prefix, flist in entries_for_title:
                    esize = sum(int(f["size"]) for f in flist)
                    db.execute(
                        "INSERT INTO dir_entry_info_tbl VALUES (?, ?, 1, 3, 0, '', '', ?, ?, ?, 0)",
                        (entry_id, prefix, esize, esize, esize),
                    )

        manifest_out.write_text(
            json.dumps(upload_entries, indent=2) + "\n", encoding="utf-8"
        )
        user_reg_subset = {target_user_hex: snapshot.registry.get(target_user_hex, {})}
        reg_out.write_text(
            json.dumps(user_reg_subset, indent=2) + "\n", encoding="utf-8"
        )

        return RestoreStaging(
            staging_dir=staging_dir,
            metadata_db=meta_out,
            manifest_json=manifest_out,
            user_registry_json=reg_out,
            assets_dir=assets_dir,
            log_file=log_file,
            target_user_hex=target_user_hex,
            target_user_name=str(
                user_row.get("user_name")
                or user_row.get("online_id")
                or backups[0].user_name
            ),
            backups=list(backups),
        )
    except BaseException:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise


# ---------------------------------------------------------------------------
# Servidor temporal de restauración (emulador origen via poc/dt_source.py)
# ---------------------------------------------------------------------------


def check_source_ports_available(
    command_port: int = 1004, data_port: int = 1005, discovery_port: int = 1006
) -> None:
    """Comprueba que UDP 1006 y TCP 1004/1005 estén libres antes de iniciar."""
    checks = [
        (socket.SOCK_DGRAM, discovery_port, "UDP"),
        (socket.SOCK_STREAM, command_port, "TCP"),
        (socket.SOCK_STREAM, data_port, "TCP"),
    ]
    for kind, port, proto in checks:
        s = socket.socket(socket.AF_INET, kind)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", port))
        except OSError as exc:
            raise RuntimeError(
                f"El puerto {proto} {port} está ocupado por otro programa (ej. GarlicTransfer). "
                "Ciérralo antes de iniciar la restauración."
            ) from exc
        finally:
            s.close()


def run_restore_server(
    staging: RestoreStaging,
    oracle_cfg: OracleConfig,
    *,
    display_name: str = DEFAULT_DISPLAY_NAME,
    system_version: str = DEFAULT_SYSTEM_VERSION,
    garlic_dir: Optional[Path] = None,
    on_log: Optional[Callable[[str], None]] = None,
    stop_event: Optional[threading.Event] = None,
) -> bool:
    """
    Arranca el servidor emulador de consola origen (dt_source.py) conectado al
    GarlicOracleRelay y sirve las partidas del staging hasta que la PS5 confirme
    el fin de la transferencia (cmd=0xb3) o el usuario cancele con Ctrl+C.
    Devuelve True si la PS5 completó la transferencia (0xB3).
    """
    log = on_log or (lambda msg: None)
    repo = attach_garlic_repo(garlic_dir)
    check_source_ports_available(1004, 1005, 1006)

    clean_name = (
        re.sub(r"[^ -~]", "", display_name).strip()[:32] or DEFAULT_DISPLAY_NAME
    )
    completed = False

    with GarlicOracleRelay(oracle_cfg, log=log) as relay:
        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{repo}{os.pathsep}{existing_pp}" if existing_pp else str(repo)
        )
        env["PYTHONUNBUFFERED"] = "1"
        env["DT_METADATA"] = str(staging.metadata_db)
        env["DT_ASSETS"] = str(staging.assets_dir)
        env["DT_MANIFEST"] = str(staging.manifest_json)
        env["DT_USER_REGISTRY"] = str(staging.user_registry_json)
        env["DT_HOST_NAME"] = clean_name
        env["DT_SYSTEM_VERSION"] = system_version
        env["DT_ORACLE_HOST"] = relay.host
        env["DT_ORACLE_PORT"] = str(relay.port)
        env["DT_AUTO_POWER"] = "1"
        env["DT_LOG"] = str(staging.log_file)
        py_exec = Path(sys.executable)
        if py_exec.name.lower() == "pythonw.exe":
            console_py = py_exec.with_name("python.exe")
            if console_py.is_file():
                py_exec = console_py

        if is_compiled_app():
            cmd = [
                sys.executable,
                "--internal-dt-source",
                "--oracle-host",
                relay.host,
                "--oracle-port",
                str(relay.port),
                "--system-version",
                system_version,
            ]
        else:
            cmd = [
                str(py_exec),
                "-u",
                "-m",
                "poc.dt_source",
                "--oracle-host",
                relay.host,
                "--oracle-port",
                str(relay.port),
                "--system-version",
                system_version,
            ]

        log(
            f"Servidor de restauración activo como '{clean_name}' (UDP 1006 / TCP 1004-1005)."
        )
        log(
            "En tu PS5 ve a: Ajustes -> Sistema -> Software del sistema -> Transferencia de datos."
        )
        log(
            f"Selecciona '{clean_name}', elige las partidas y confirma la transferencia."
        )
        log(
            "(No necesitas pulsar ningún botón extra: la aprobación del PC es automática. Ctrl+C para cancelar).\n"
        )

        proc = subprocess.Popen(
            cmd,
            cwd=str(repo),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0),

        )

        def _watch_stop() -> None:
            assert stop_event is not None
            stop_event.wait()
            if proc.poll() is None:
                try:
                    if proc.stdin is not None:
                        proc.stdin.write("quit\n")
                        proc.stdin.flush()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.terminate()

        if stop_event is not None:
            threading.Thread(target=_watch_stop, daemon=True).start()

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                if not line:
                    continue
                if "[ddp]" in line and "SRCH" in line:
                    log(f"[PS5 detectó el PC] {line}")
                elif "[power]" in line or "power-button simulation signalled" in line:
                    log(
                        "[Aprobación automática] Aceptando solicitud de transferencia en el PC..."
                    )
                elif "[data] GFP5 file complete" in line:
                    log(f"[Enviado] {line}")
                elif "[data] response complete cmd=0xb3" in line:
                    log(
                        "[OK] La PS5 confirmó la recepción completa (cmd=0xb3). Esperando cierre de consola..."
                    )
                    completed = True
                    time.sleep(2.5)
                    break
                elif any(
                    tag in line
                    for tag in (
                        "[tcp]",
                        "[data] GFP5 id=",
                        "[data] connection",
                        "[cmd] session ended",
                        "error",
                        "Error",
                        "[compat]",
                    )
                ):
                    log(f"  {line}")
        except KeyboardInterrupt:
            log("Restauración cancelada por el usuario; deteniendo servidor...")
            raise
        finally:
            if proc.poll() is None:
                try:
                    if proc.stdin is not None:
                        proc.stdin.write("quit\n")
                        proc.stdin.flush()
                    proc.wait(timeout=3)
                except Exception:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
    return completed


# ---------------------------------------------------------------------------
# Asistente interactivo aislado de restauración (CLI)
# ---------------------------------------------------------------------------


def _fmt_size(num_bytes: int) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def _parse_indices(raw: str, max_len: int) -> list[int]:
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    if not tokens or not all(re.fullmatch(r"\d+(?:-\d+)?", t) for t in tokens):
        raise ValueError("Introduce números separados por coma (ej: 1 o 1,3).")
    out: list[int] = []
    for tok in tokens:
        if "-" in tok:
            a, b = (int(x) for x in tok.split("-", 1))
            if a > b:
                a, b = b, a
            for n in range(a, b + 1):
                if 1 <= n <= max_len:
                    out.append(n - 1)
        else:
            n = int(tok)
            if 1 <= n <= max_len:
                out.append(n - 1)
    if not out:
        raise ValueError(f"Ningún número está entre 1 y {max_len}.")
    return list(dict.fromkeys(out))


def run_restore_cli(
    *,
    backup_root: Path,
    data_dir: Path = DEFAULT_DATA_DIR,
    config_path: Optional[Path] = None,
    garlic_dir: Optional[Path] = None,
    include_history: bool = False,
    verify_only: bool = False,
    dry_run: bool = False,
    display_name: str = DEFAULT_DISPLAY_NAME,
    system_version: str = DEFAULT_SYSTEM_VERSION,
) -> int:
    print("============================================================")
    print("  MÓDULO DE RESTAURACIÓN DE PARTIDAS PS5 (Aislado)")
    print("  Verificación SHA-256 + Staging Temporal Limpio")
    print("============================================================")

    backups = discover_local_backups(backup_root, include_history=include_history)
    if not backups:
        print(f"\nNo se encontraron respaldos de partidas en: {backup_root.resolve()}")
        return 1

    # Modo verificación offline de toda la biblioteca de backups
    if verify_only:
        print(
            f"\nVerificando integridad SHA-256 de {len(backups)} respaldo(s) en {backup_root.resolve()}...\n"
        )
        ok_count = 0
        for b in backups:
            ok, errs = verify_backup_integrity(b)
            status = "OK   " if ok else "ERROR"
            print(
                f"  [{status}] {b.platform:3} | {b.title_id:9} | {b.game_name[:30]:30} | "
                f"{b.user_name[:14]:14} | {b.version_label:18} | {_fmt_size(b.expected_size):>10}"
            )
            if ok:
                ok_count += 1
            else:
                for err in errs:
                    print(f"          -> {err}")
        print(f"\nResultado: {ok_count}/{len(backups)} respaldos íntegros.")
        return 0 if ok_count == len(backups) else 2

    snapshots = load_console_snapshots(backup_root)
    if not snapshots:
        print(
            f"\nNo se encontró ningún snapshot de consola en {backup_root.resolve() / '_Consola'}.\n"
            "Conecta primero en modo lectura y ejecuta la opción [3] (Respaldar Perfiles) del Hub."
        )
        return 1

    # Elegir snapshot de consola destino si hay más de uno
    snapshot = snapshots[0]
    if len(snapshots) > 1:
        print("\nSnapshots de consola disponibles:")
        for idx, s in enumerate(snapshots, 1):
            print(
                f"  [{idx}] Consola {s.console_id} ({len(s.users_by_hex)} usuarios) — {s.snapshot_dir}"
            )
        pick = input("Elige consola destino (Enter=1): ").strip() or "1"
        snapshot = snapshots[int(pick) - 1]
    else:
        print(
            f"\nSnapshot de consola destino: {snapshot.console_id} ({len(snapshot.users_by_hex)} usuarios)"
        )

    # Listar respaldos disponibles
    print(
        "\n  #  Plat TitleID    Juego                           Usuario         Versión             Tamaño"
    )
    print("-" * 102)
    for idx, b in enumerate(backups, 1):
        gname = b.game_name[:30] + ("…" if len(b.game_name) > 30 else "")
        uname = b.user_name[:14] + ("…" if len(b.user_name) > 14 else "")
        print(
            f"{idx:3d}  {b.platform:4} {b.title_id:9}  {gname:31} "
            f"{uname:15} {b.version_label[:18]:18}  {_fmt_size(b.expected_size):>10}"
        )

    raw_sel = input(
        "\nElige la(s) partida(s) a restaurar (ej: 1 o 1,2 | 'q' para salir): "
    ).strip()
    if not raw_sel or raw_sel.lower() in ("q", "quit", "salir"):
        return 0
    selected = [backups[i] for i in _parse_indices(raw_sel, len(backups))]

    # Construir y verificar staging temporal
    print("")
    staging = build_restore_staging(
        selected,
        snapshot,
        garlic_dir=garlic_dir,
        on_log=lambda m: print(f"  [restore] {m}", flush=True),
    )

    try:
        total_bytes = sum(b.expected_size for b in staging.backups)
        print("\n============================================================")
        print("  VERIFICACIÓN SUPERADA — RESUMEN DE RESTAURACIÓN")
        print("============================================================")
        print(f"  Consola destino : {snapshot.console_id}")
        print(
            f"  Usuario destino : {staging.target_user_name} [{staging.target_user_hex}]"
        )
        print(
            f"  Partidas ({len(staging.backups)})    : {_fmt_size(total_bytes)} en total"
        )
        for b in staging.backups:
            print(
                f"    - {b.platform} | {b.title_id} | {b.game_name} ({b.version_label})"
            )

        if dry_run:
            print(
                f"\n[DRY-RUN OK] Staging verificado y generado sin errores en:\n  {staging.staging_dir}"
            )
            print(
                "  (No se abrieron puertos ni se contactó con ninguna PS5. Limpiando staging temporal...)"
            )
            return 0

        print("\n  AVISO IMPORTANTE:")
        print(
            "  Esta operación sobrescribirá en tu PS5 ÚNICAMENTE las partidas listadas arriba."
        )
        print("  Tus demás juegos, capturas y otras partidas NO se modificarán.")
        confirm = input(
            "\nEscribe exactamente RESTAURAR para iniciar el servidor (o Enter para cancelar): "
        ).strip()
        if confirm != "RESTAURAR":
            print("Operación cancelada. No se inició ningún servidor.")
            return 0

        settings = load_app_settings(data_dir)
        oracle_cfg = (
            load_oracle_config(config_path)
            if config_path
            else settings.to_oracle_config()
        )

        print("")
        ok = run_restore_server(
            staging,
            oracle_cfg,
            display_name=display_name,
            system_version=system_version,
            garlic_dir=garlic_dir,
            on_log=lambda m: print(f"  {m}", flush=True),
        )
        if ok:
            print("\n[OK] Transferencia completada. Revisa la pantalla de tu PS5.")
            return 0
        print("\n[AVISO] El servidor finalizó antes de recibir confirmación 0xB3.")
        return 1
    except KeyboardInterrupt:
        print("\n[restore] Cancelado por el usuario. Staging temporal limpiado.")
        return 130
    finally:
        staging.cleanup()


def _cli_main() -> int:
    p = argparse.ArgumentParser(
        description="Módulo aislado de restauración de partidas PS5 (con verificación SHA-256)."
    )
    p.add_argument(
        "--backup-dir",
        type=Path,
        help="Carpeta de backups (defecto: settings.json o ./Backups_PS5)",
    )
    p.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    p.add_argument("--config", type=Path, help="config.json / config.ini opcional")
    p.add_argument("--garlic-dir", type=Path)
    p.add_argument(
        "--history",
        action="store_true",
        help="Mostrar también versiones previas en _Historial/*.zip",
    )
    p.add_argument(
        "--verify",
        action="store_true",
        help="Solo comprobar integridad SHA-256 de todos los backups (offline)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Validar SHA-256 y construir staging metadata.db sin abrir puertos (offline)",
    )
    p.add_argument(
        "--name",
        default=DEFAULT_DISPLAY_NAME,
        help="Nombre visible del PC en el menú de la PS5",
    )
    p.add_argument(
        "--system-version",
        default=DEFAULT_SYSTEM_VERSION,
        help="Versión anunciada por DDP",
    )
    args = p.parse_args()

    settings = load_app_settings(args.data_dir)
    backup_root = args.backup_dir or Path(settings.backup_dir or DEFAULT_BACKUP_DIR)
    return run_restore_cli(
        backup_root=backup_root,
        data_dir=args.data_dir,
        config_path=args.config,
        garlic_dir=args.garlic_dir,
        include_history=args.history,
        verify_only=args.verify,
        dry_run=args.dry_run,
        display_name=args.name,
        system_version=args.system_version,
    )


if __name__ == "__main__":
    raise SystemExit(_cli_main())
