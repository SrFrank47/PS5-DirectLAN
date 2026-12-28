#!/usr/bin/env python3
"""
Paso 1 (Suite Completa): Motor de respaldo incremental y versionado de partidas guardadas
(PS5/PS4) + auditoría de almacenamiento, 100 % SOLO LECTURA.

Reutiliza ReadOnlyMediaSession y el protocolo verificado de GarlicTransfer:
  - Lectura de catálogo: dir_entry_info_tbl (target_type=3) + users_savedata_tbl + user_info_tbl
  - Lectura de partidas: 0xB2(2, entry_id) -> stream GFP5 directo a disco (.staging -> atómico)
  - Registro de cuenta:  0xB5 (ACCOUNT_REGISTRY) guardado para futura restauración
  - Cierre limpio:       DisconnectPS5 (0x94) gestionado por ReadOnlyMediaSession

GPL-3.0-or-later
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import struct
import time
import zipfile
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Optional

from .app_config import DEFAULT_DATA_DIR, load_app_settings
from .media_transfer import (
    GFP5_FINAL_FLAG_OFFSET,
    GFP5_HEADER_SIZE,
    GFP5_MAGIC,
    GFP5_MODE_OFFSET,
    GFP5_MTIME_OFFSET,
    GFP5_PATH_SLICE,
    GFP5_SIZE_OFFSET,
    ConnectionOptions,
    ReadOnlyMediaSession,
    TitleResolver,
    attach_garlic_repo,
    sanitize_windows_component,
)
from .oracle_relay import load_oracle_config

B2_TYPE_ENTRY = 2
BACKUP_MANIFEST_NAME = ".ps5backup.json"
HISTORY_DIR_NAME = "_Historial"
BACKUP_FORMAT_VERSION = 1

SAVE_DIR_RE = re.compile(
    r"^/user/home/([0-9a-fA-F]{8})/(savedata_prospero|savedata)/((?:PPSA|CUSA)[0-9]{5})(?:/(.*))?$"
)
ACCOUNT_HEX_RE = re.compile(r"^[0-9a-f]{16}$")


# ---------------------------------------------------------------------------
# Modelos de datos (desacoplados de la UI)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConsoleUser:
    user_id_int: int
    user_id_hex: str  # 8 hex minúsculas, ej. '126f0124'
    name: str
    account_id_hex: Optional[str]
    target_owner: bool


@dataclass(frozen=True)
class SaveEntry:
    entry_id: int
    source_path: str  # ej. '/user/home/126f0124/savedata_prospero/PPSA01547/'
    user_id_hex: str
    user_name: str
    account_id_hex: Optional[str]
    save_type: str  # 'savedata_prospero' | 'savedata'
    platform: str  # 'PS5' | 'PS4'
    title_id: str
    game_name: str
    size: int
    last_modified_time: int  # Unix timestamp de users_savedata_tbl (0 si desconocido)
    subpath: str = ""  # raramente presente; vacío en saves estándar

    @property
    def modified_dt(self) -> Optional[datetime]:
        if 0 < self.last_modified_time < (1 << 33):
            return datetime.fromtimestamp(self.last_modified_time)
        return None

    def destination_dir(self, backup_root: Path) -> Path:
        user_folder = sanitize_windows_component(
            f"{self.user_name} [{self.user_id_hex}]", fallback=self.user_id_hex
        )
        game_folder = sanitize_windows_component(
            f"{self.game_name} [{self.title_id}]", fallback=self.title_id
        )
        base = (
            Path(backup_root).expanduser().resolve()
            / user_folder
            / game_folder
            / self.platform
        )
        if self.subpath:
            safe_parts = [
                sanitize_windows_component(p, fallback="sub")
                for p in PurePosixPath(self.subpath).parts
                if p not in ("", ".", "..", "/")
            ]
            if safe_parts:
                base = base.joinpath(*safe_parts)
        return base


@dataclass
class SaveFilter:
    games: Optional[list[str]] = None  # TitleIDs o fragmentos de nombre
    users: Optional[list[str]] = None  # user_id_hex o fragmentos de nombre
    platform: str = "all"  # 'all' | 'PS5' | 'PS4'
    min_size: Optional[int] = None
    max_size: Optional[int] = None

    def matches(self, entry: SaveEntry) -> bool:
        if (
            self.platform.upper() in ("PS5", "PS4")
            and entry.platform != self.platform.upper()
        ):
            return False

        if self.users:
            needles = [u.strip().lower() for u in self.users if u.strip()]
            if needles:
                if not any(
                    n == entry.user_id_hex
                    or n in entry.user_id_hex
                    or n in entry.user_name.lower()
                    for n in needles
                ):
                    return False

        if self.games:
            needles = [g.strip().lower() for g in self.games if g.strip()]
            if needles:
                hay_id = entry.title_id.lower()
                hay_name = entry.game_name.lower()
                if not any(
                    n == hay_id or n in hay_id or n in hay_name for n in needles
                ):
                    return False

        if self.min_size is not None and entry.size < self.min_size:
            return False
        if self.max_size is not None and entry.size > self.max_size:
            return False

        return True


@dataclass
class SaveCatalog:
    users: dict[str, ConsoleUser]
    entries: list[SaveEntry]

    def filter(self, flt: SaveFilter) -> list[SaveEntry]:
        return [e for e in self.entries if flt.matches(e)]


@dataclass
class SaveProgress:
    phase: str  # 'file' | 'skip' | 'archive' | 'done'
    entry: Optional[SaveEntry]
    current_filename: str
    completed_entries: int
    total_entries: int
    bytes_received: int
    bytes_total: int
    bytes_per_second: Optional[float]
    eta_seconds: Optional[int]


@dataclass
class SaveBackupReport:
    backed_up: list[Path] = field(default_factory=list)
    skipped_unchanged: list[Path] = field(default_factory=list)
    archived_previous: list[Path] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    bytes_written: int = 0
    elapsed_seconds: float = 0.0


@dataclass
class StorageAudit:
    categories: dict[str, dict]  # 'apps' | 'saves' | 'media' | 'profiles'
    total_bytes: int
    top_apps: list[dict]
    saves_by_user: list[dict]
    media_summary: dict


# ---------------------------------------------------------------------------
# Lectura offline de catálogo de partidas y auditoría de almacenamiento
# ---------------------------------------------------------------------------


def _extract_account_id(row: sqlite3.Row) -> Optional[str]:
    uuid_val = row["uuid"] if "uuid" in row.keys() else None
    if (
        isinstance(uuid_val, str)
        and ACCOUNT_HEX_RE.fullmatch(uuid_val.lower())
        and int(uuid_val, 16)
    ):
        return uuid_val.lower()
    raw_acc = row["account_id"] if "account_id" in row.keys() else None
    if isinstance(raw_acc, int) or (
        isinstance(raw_acc, str) and raw_acc.lstrip("-").isdecimal()
    ):
        num = int(raw_acc)
        if -(1 << 63) <= num < 0:
            num += 1 << 64
        if 0 < num < (1 << 64):
            return f"{num:016x}"
    return None


def load_save_catalog(
    metadata_db_path: Path, garlic_dir: Optional[Path] = None
) -> SaveCatalog:
    db_path = Path(metadata_db_path).expanduser().resolve()
    if not db_path.is_file():
        raise FileNotFoundError(f"metadata.db no encontrado en: {db_path}")

    resolver = TitleResolver(garlic_dir)
    uri = f"{db_path.as_uri()}?mode=ro"

    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        resolver.merge_app_info(db)

        users: dict[str, ConsoleUser] = {}
        for urow in db.execute(
            "SELECT * FROM user_info_tbl ORDER BY user_id"
        ).fetchall():
            uid_int = int(urow["user_id"])
            uid_hex = f"{uid_int:08x}"
            display = (
                str(urow["user_name"] or "").strip()
                or str(urow["online_id"] or "").strip()
                or str(urow["login_id"] or "").strip()
                or uid_hex
            )
            users[uid_hex] = ConsoleUser(
                user_id_int=uid_int,
                user_id_hex=uid_hex,
                name=display,
                account_id_hex=_extract_account_id(urow),
                target_owner=bool(urow["target_owner"]),
            )

        # Mapa de timestamps reales desde users_savedata_tbl
        mtime_map: dict[tuple[int, str], int] = {}
        for srow in db.execute(
            "SELECT user_id, title_id, path_to_title_id, last_modified_time FROM users_savedata_tbl"
        ).fetchall():
            uid_int = int(srow["user_id"])
            ts = int(srow["last_modified_time"] or 0)
            for col in ("title_id", "path_to_title_id"):
                tid = str(srow[col] or "").strip().upper()
                if tid:
                    key = (uid_int, tid)
                    if ts > mtime_map.get(key, 0):
                        mtime_map[key] = ts

        dir_rows = db.execute(
            "SELECT id, path, actual_size FROM dir_entry_info_tbl WHERE target_type = 3 ORDER BY id"
        ).fetchall()

    entries: list[SaveEntry] = []
    for row in dir_rows:
        src_path = str(row["path"])
        match = SAVE_DIR_RE.fullmatch(src_path)
        if not match:
            continue
        user_hex = match.group(1).lower()
        save_type = match.group(2)
        title_id = match.group(3).upper()
        subpath = (match.group(4) or "").strip("/")

        user_obj = users.get(user_hex)
        user_name = user_obj.name if user_obj else user_hex
        uid_int = user_obj.user_id_int if user_obj else int(user_hex, 16)
        account_hex = user_obj.account_id_hex if user_obj else None

        entries.append(
            SaveEntry(
                entry_id=int(row["id"]),
                source_path=src_path,
                user_id_hex=user_hex,
                user_name=user_name,
                account_id_hex=account_hex,
                save_type=save_type,
                platform="PS5" if save_type == "savedata_prospero" else "PS4",
                title_id=title_id,
                game_name=resolver.resolve(title_id),
                size=int(row["actual_size"]),
                last_modified_time=mtime_map.get((uid_int, title_id), 0),
                subpath=subpath,
            )
        )

    # Ordenar por más reciente primero, luego por nombre
    entries.sort(key=lambda e: (-e.last_modified_time, e.game_name.lower(), e.entry_id))
    return SaveCatalog(users=users, entries=entries)


def build_storage_audit(
    metadata_db_path: Path, garlic_dir: Optional[Path] = None
) -> StorageAudit:
    """Genera una auditoría completa del almacenamiento de la PS5 sin conectar a la consola."""
    db_path = Path(metadata_db_path).expanduser().resolve()
    if not db_path.is_file():
        raise FileNotFoundError(f"metadata.db no encontrado en: {db_path}")

    save_catalog = load_save_catalog(db_path, garlic_dir)
    uri = f"{db_path.as_uri()}?mode=ro"

    cat_names = {0: "profiles", 1: "apps", 2: "media", 3: "saves"}
    categories: dict[str, dict] = {
        name: {"entries": 0, "bytes": 0} for name in cat_names.values()
    }

    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        for r in db.execute(
            "SELECT target_type, COUNT(*) AS cnt, COALESCE(SUM(actual_size), 0) AS total "
            "FROM dir_entry_info_tbl GROUP BY target_type"
        ).fetchall():
            key = cat_names.get(int(r["target_type"]))
            if key:
                categories[key] = {"entries": int(r["cnt"]), "bytes": int(r["total"])}

        # Apps instaladas ordenadas por tamaño real (app + DLC + descargas)
        app_names = {
            str(r["title_id"]).upper(): str(r["title_name"])
            for r in db.execute(
                "SELECT title_id, title_name FROM app_info_tbl"
            ).fetchall()
        }
        top_apps = []
        for r in db.execute(
            "SELECT title_id, COALESCE(SUM(actual_size), 0) AS total "
            "FROM dir_entry_info_tbl WHERE target_type = 1 AND title_id != '' "
            "GROUP BY title_id ORDER BY total DESC"
        ).fetchall():
            tid = str(r["title_id"]).upper()
            top_apps.append(
                {
                    "title_id": tid,
                    "name": app_names.get(tid, tid),
                    "bytes": int(r["total"]),
                }
            )

        media_rows = db.execute(
            "SELECT file_type, COUNT(*) AS cnt, COALESCE(SUM(size), 0) AS total "
            "FROM capture_info_tbl WHERE excluded_flag = 0 GROUP BY file_type"
        ).fetchall()
        media_by_type = {
            int(r["file_type"]): (int(r["cnt"]), int(r["total"])) for r in media_rows
        }

    # Partidas agrupadas por usuario
    by_user: dict[str, dict] = {}
    for e in save_catalog.entries:
        u = by_user.setdefault(
            e.user_id_hex,
            {
                "user_id_hex": e.user_id_hex,
                "user_name": e.user_name,
                "ps5_saves": 0,
                "ps4_saves": 0,
                "bytes": 0,
            },
        )
        if e.platform == "PS5":
            u["ps5_saves"] += 1
        else:
            u["ps4_saves"] += 1
        u["bytes"] += e.size
    saves_by_user = sorted(
        by_user.values(), key=lambda x: (-x["bytes"], x["user_name"].lower())
    )

    media_summary = {
        "photos_count": media_by_type.get(1, (0, 0))[0],
        "photos_bytes": media_by_type.get(1, (0, 0))[1],
        "videos_count": media_by_type.get(2, (0, 0))[0],
        "videos_bytes": media_by_type.get(2, (0, 0))[1],
        "total_bytes": categories["media"]["bytes"],
    }
    total_bytes = sum(c["bytes"] for c in categories.values())
    return StorageAudit(
        categories=categories,
        total_bytes=total_bytes,
        top_apps=top_apps,
        saves_by_user=saves_by_user,
        media_summary=media_summary,
    )


# ---------------------------------------------------------------------------
# Verificación local incremental e historial versionado (.zip ZIP_STORED)
# ---------------------------------------------------------------------------


def read_backup_manifest(dest_dir: Path) -> Optional[dict]:
    manifest_path = dest_dir / BACKUP_MANIFEST_NAME
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def classify_local_backup(entry: SaveEntry, backup_root: Path) -> str:
    """
    Evalúa el estado local de una partida sin usar la red:
      - 'missing'  : nunca se ha respaldado (o faltan archivos)
      - 'outdated' : existe copia local pero cambió fecha o tamaño en la PS5
      - 'synced'   : existe copia local íntegra y coincide fecha + tamaño
    """
    dest_dir = entry.destination_dir(backup_root)
    manifest = read_backup_manifest(dest_dir)
    if manifest is None:
        return "missing"

    files = manifest.get("files")
    if not isinstance(files, list) or not files or not manifest.get("final_header"):
        return "missing"

    for item in files:
        rel = item.get("relative_file") or item.get("file")
        if not isinstance(rel, str):
            return "missing"
        fpath = dest_dir / Path(rel)
        if not fpath.is_file() or fpath.stat().st_size != int(item.get("size", -1)):
            return "missing"

    stored_size = int(manifest.get("expected_size", -1))
    stored_mtime = int(manifest.get("last_modified_time", 0))
    if stored_size != entry.size:
        return "outdated"
    if entry.last_modified_time > 0 and stored_mtime != entry.last_modified_time:
        return "outdated"
    return "synced"


def count_local_saves_status(entries: Iterable[SaveEntry], backup_root: Path) -> dict:
    synced = outdated = missing = 0
    pending_bytes = total_bytes = 0
    for e in entries:
        total_bytes += e.size
        st = classify_local_backup(e, backup_root)
        if st == "synced":
            synced += 1
        elif st == "outdated":
            outdated += 1
            pending_bytes += e.size
        else:
            missing += 1
            pending_bytes += e.size
    return {
        "total": synced + outdated + missing,
        "synced": synced,
        "outdated": outdated,
        "missing": missing,
        "pending_count": outdated + missing,
        "pending_bytes": pending_bytes,
        "total_bytes": total_bytes,
    }


def _archive_existing_backup(dest_dir: Path, keep_history: int) -> Optional[Path]:
    """Archiva la copia anterior en _Historial/<timestamp>.zip (ZIP_STORED, sin recompresión)."""
    if keep_history <= 0:
        return None
    old_manifest = read_backup_manifest(dest_dir)
    if old_manifest is None:
        return None

    history_dir = dest_dir / HISTORY_DIR_NAME
    history_dir.mkdir(parents=True, exist_ok=True)
    ts_val = int(old_manifest.get("last_modified_time") or 0)
    stamp = (
        datetime.fromtimestamp(ts_val).strftime("%Y%m%d_%H%M%S")
        if 0 < ts_val < (1 << 33)
        else datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    zip_path = history_dir / f"backup_{stamp}.zip"
    counter = 1
    while zip_path.exists():
        zip_path = history_dir / f"backup_{stamp}_{counter}.zip"
        counter += 1

    tmp_zip = zip_path.with_suffix(".zip.tmp")
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_STORED) as zf:
            manifest_file = dest_dir / BACKUP_MANIFEST_NAME
            if manifest_file.is_file():
                zf.write(manifest_file, BACKUP_MANIFEST_NAME)
            for item in old_manifest.get("files", []):
                rel = item.get("relative_file") or item.get("file")
                if not rel:
                    continue
                src = dest_dir / Path(rel)
                if src.is_file():
                    zf.write(src, PurePosixPath(rel).as_posix())
        os.replace(tmp_zip, zip_path)
    except BaseException:
        tmp_zip.unlink(missing_ok=True)
        raise

    # Rotar historial para conservar solo las últimas `keep_history` versiones
    archives = sorted(
        history_dir.glob("backup_*.zip"), key=lambda p: p.stat().st_mtime, reverse=True
    )
    for stale in archives[keep_history:]:
        try:
            stale.unlink()
        except OSError:
            pass
    return zip_path


# ---------------------------------------------------------------------------
# Descarga 100 % SOLO LECTURA de partidas sobre una sesión activa
# ---------------------------------------------------------------------------


def capture_console_profile_snapshot(
    session: ReadOnlyMediaSession,
    backup_root: Path,
    console_id: str,
    on_log: Optional[Callable[[str], None]] = None,
) -> Path:
    """
    Guarda metadata.db + registro de usuarios 0xB5 (0x8C0) en Backups_PS5/_Consola/<ConsoleID>/
    para que los respaldos de partidas sean 100 % restaurables en el futuro.
    """
    from poc.dt_download import ACCOUNT_REGISTRY, read_user_registry

    log = on_log or (lambda msg: None)
    assert session._data is not None
    assert session.metadata_db_path is not None

    clean_cid = re.sub(r"[^0-9A-Fa-f]", "", console_id).upper() or "PS5"
    snap_dir = Path(backup_root).expanduser().resolve() / "_Consola" / clean_cid
    snap_dir.mkdir(parents=True, exist_ok=True)

    meta_copy = snap_dir / "metadata.db"
    shutil.copyfile(session.metadata_db_path, meta_copy)

    # Leer registro de cuentas (solo lectura, comando 0xB5)
    with closing(sqlite3.connect(meta_copy)) as db:
        user_ids = [
            int(r[0])
            for r in db.execute("SELECT user_id FROM user_info_tbl ORDER BY user_id")
        ]

    registry: dict[str, dict[str, str]] = {}
    session._data.sock.settimeout(15)
    try:
        for uid in user_ids:
            for key, value_type, size in ACCOUNT_REGISTRY:
                val = read_user_registry(session._data, uid, key, value_type, size)
                if val is not None:
                    stripped = val.rstrip(b"\0")
                    if stripped and all(0x20 <= b < 0x7F for b in stripped):
                        registry.setdefault(f"{uid:08x}", {})[f"{key:#x}"] = val.hex()
    except Exception as exc:  # noqa: BLE001
        log(f"Aviso leyendo registro de usuario 0xB5: {type(exc).__name__}")
    finally:
        session._data.sock.settimeout(310)

    (snap_dir / "user-registry.json").write_text(
        json.dumps(registry, indent=2) + "\n", encoding="utf-8"
    )
    return snap_dir


def _safe_relative_save_path(
    entry_source_path: str, file_source_path: str
) -> PurePosixPath:
    prefix = entry_source_path.rstrip("/") + "/"
    if file_source_path.startswith(prefix):
        rel_str = file_source_path[len(prefix) :]
    else:
        rel_str = PurePosixPath(file_source_path).name

    parts = [
        sanitize_windows_component(p, fallback="file", max_len=180)
        for p in PurePosixPath(rel_str).parts
        if p not in ("", ".", "..", "/")
    ]
    if not parts:
        raise ValueError(f"Ruta de archivo de partida inválida: {file_source_path!r}")
    return PurePosixPath(*parts)


def backup_saves_on_session(
    session: ReadOnlyMediaSession,
    selected_entries: list[SaveEntry],
    backup_root: Path,
    *,
    console_id: str = "",
    force: bool = False,
    keep_history: int = 3,
    on_log: Optional[Callable[[str], None]] = None,
    on_progress: Optional[Callable[[SaveProgress], None]] = None,
) -> SaveBackupReport:
    """
    Respalda las partidas seleccionadas sobre una ReadOnlyMediaSession ya abierta.
      - Omite al instante las partidas 'synced' (sin enviar 0xB2) salvo force=True.
      - Descarga atómicamente en '.staging_<id>', valida tamaño y SHA-256, preserva
        fechas originales (GFP5 0xD0) y archiva la versión previa en _Historial/.
    """
    from poc.dt_psk_client import recv_record

    if session._data is None or session.metadata_db_path is None:
        raise RuntimeError("La sesión de Data Transfer no está conectada.")

    log = on_log or (lambda msg: None)
    backup_root = Path(backup_root).expanduser().resolve()
    report = SaveBackupReport()
    started = time.monotonic()

    if not selected_entries:
        return report

    # Guardar snapshot de metadatos/registro de la consola (rápido, < 1s)
    try:
        capture_console_profile_snapshot(session, backup_root, console_id, on_log=log)
    except Exception as exc:  # noqa: BLE001
        log(f"Aviso guardando snapshot de consola: {exc}")

    # Clasificar partidas sin cambios vs. pendientes
    pending: list[SaveEntry] = []
    total_entries = len(selected_entries)
    completed_entries = 0

    for entry in selected_entries:
        status = classify_local_backup(entry, backup_root)
        if not force and status == "synced":
            completed_entries += 1
            dest_dir = entry.destination_dir(backup_root)
            report.skipped_unchanged.append(dest_dir)
            if on_progress is not None:
                on_progress(
                    SaveProgress(
                        phase="skip",
                        entry=entry,
                        current_filename=entry.game_name,
                        completed_entries=completed_entries,
                        total_entries=total_entries,
                        bytes_received=0,
                        bytes_total=0,
                        bytes_per_second=None,
                        eta_seconds=None,
                    )
                )
        else:
            pending.append(entry)

    if not pending:
        report.elapsed_seconds = time.monotonic() - started
        log(
            f"Todas las partidas seleccionadas ({len(report.skipped_unchanged)}) ya están actualizadas."
        )
        if on_progress is not None:
            on_progress(
                SaveProgress(
                    "done", None, "", completed_entries, total_entries, 0, 0, None, 0
                )
            )
        return report

    bytes_total = sum(e.size for e in pending)
    bytes_received = 0
    rate_start = time.monotonic()
    last_emit = 0.0

    def emit(
        phase: str, entry: Optional[SaveEntry], fname: str, force_emit: bool = False
    ) -> None:
        nonlocal last_emit
        if on_progress is None:
            return
        now = time.monotonic()
        if not force_emit and (now - last_emit) < 0.2:
            return
        last_emit = now
        elapsed = now - rate_start
        bps = (
            (bytes_received / elapsed)
            if elapsed >= 0.3 and bytes_received > 0
            else None
        )
        eta = (
            int(max(0, bytes_total - bytes_received) / bps)
            if (bps and bps > 0)
            else None
        )
        on_progress(
            SaveProgress(
                phase=phase,
                entry=entry,
                current_filename=fname,
                completed_entries=completed_entries,
                total_entries=total_entries,
                bytes_received=bytes_received,
                bytes_total=bytes_total,
                bytes_per_second=bps,
                eta_seconds=eta,
            )
        )

    for entry in pending:
        dest_dir = entry.destination_dir(backup_root)
        dest_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = dest_dir / f".staging_{entry.entry_id}_{os.getpid()}"
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)

        sub = session._data.request(
            0xB2, struct.pack("<II", B2_TYPE_ENTRY, entry.entry_id)
        )
        result, _ = session._data.response(0xB2, sub)
        if result != 0:
            shutil.rmtree(staging_dir, ignore_errors=True)
            msg = f"La PS5 rechazó 0xB2(2, {entry.entry_id}) ({entry.game_name}) con código {result:#x}"
            report.errors.append(msg)
            log(f"Aviso: {msg}")
            continue

        downloaded_files: list[dict] = []
        final_header_hex = ""

        try:
            while True:
                header = recv_record(
                    session._data.sock,
                    session._data.recv_key,
                    session._data.recv_nonce,
                    session._data.recv_sequence,
                )
                session._data.recv_sequence += 1

                if (
                    len(header) != GFP5_HEADER_SIZE
                    or struct.unpack_from("<I", header, 0)[0] != GFP5_MAGIC
                ):
                    raise ValueError(f"Cabecera GFP5 inválida ({len(header)} bytes)")
                file_id = struct.unpack_from("<I", header, 4)[0]
                if file_id != entry.entry_id:
                    raise ValueError(
                        f"entry_id inesperado en GFP5: {file_id} != {entry.entry_id}"
                    )
                if header[GFP5_FINAL_FLAG_OFFSET]:
                    final_header_hex = header.hex()
                    break

                mode = struct.unpack_from("<H", header, GFP5_MODE_OFFSET)[0]
                size = struct.unpack_from("<Q", header, GFP5_SIZE_OFFSET)[0]
                gfp5_mtime = struct.unpack_from("<Q", header, GFP5_MTIME_OFFSET)[0]
                source_file_path = (
                    header[GFP5_PATH_SLICE]
                    .split(b"\0", 1)[0]
                    .decode("utf-8", errors="replace")
                )

                # Directorios dentro de GFP5 no llevan bloques de datos
                if mode and stat.S_ISDIR(mode):
                    continue

                rel_posix = _safe_relative_save_path(
                    entry.source_path, source_file_path
                )
                staged_file = staging_dir.joinpath(*rel_posix.parts)
                staged_file.parent.mkdir(parents=True, exist_ok=True)

                digest = hashlib.sha256()
                written = 0
                remaining = size
                display_name = f"{entry.game_name}/{rel_posix.name}"
                emit("file", entry, display_name, force_emit=True)

                with staged_file.open("wb") as out_stream:
                    while remaining > 0:
                        chunk = recv_record(
                            session._data.sock,
                            session._data.recv_key,
                            session._data.recv_nonce,
                            session._data.recv_sequence,
                        )
                        session._data.recv_sequence += 1
                        if len(chunk) > remaining:
                            chunk = chunk[:remaining]
                        out_stream.write(chunk)
                        digest.update(chunk)
                        n = len(chunk)
                        written += n
                        remaining -= n
                        bytes_received += n
                        emit("file", entry, display_name)
                    out_stream.flush()

                if written != size or staged_file.stat().st_size != size:
                    raise IOError(
                        f"Tamaño inconsistente en {rel_posix.name}: {written} != {size}"
                    )

                if 0 < gfp5_mtime < (1 << 33):
                    try:
                        os.utime(staged_file, (gfp5_mtime, gfp5_mtime))
                    except OSError:
                        pass

                downloaded_files.append(
                    {
                        "path": source_file_path,
                        "file": rel_posix.name,
                        "relative_file": rel_posix.as_posix(),
                        "size": size,
                        "sha256": digest.hexdigest(),
                        "header": header.hex(),
                    }
                )
                report.bytes_written += written

            if not downloaded_files or not final_header_hex:
                raise ValueError(
                    f"Partida {entry.title_id} incompleta (sin archivos o sin cabecera final)."
                )

            # Archivar copia anterior en _Historial/ si existía
            if keep_history > 0 and (dest_dir / BACKUP_MANIFEST_NAME).is_file():
                emit(
                    "archive",
                    entry,
                    f"Archivando versión previa de {entry.game_name}...",
                    force_emit=True,
                )
                archived = _archive_existing_backup(dest_dir, keep_history)
                if archived is not None:
                    report.archived_previous.append(archived)

            # Limpiar archivos antiguos del directorio destino (preservando _Historial y .staging)
            for child in list(dest_dir.iterdir()):
                if child.name == HISTORY_DIR_NAME or child == staging_dir:
                    continue
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink(missing_ok=True)

            # Mover nuevos archivos desde staging al directorio destino
            for item in downloaded_files:
                rel_parts = PurePosixPath(item["relative_file"]).parts
                src = staging_dir.joinpath(*rel_parts)
                dst = dest_dir.joinpath(*rel_parts)
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(src, dst)

            # Escribir manifiesto compatible con verificación incremental y futura restauración
            manifest_doc = {
                "format": "ps5-media-extractor-save-backup",
                "version": BACKUP_FORMAT_VERSION,
                "backed_up_at": datetime.now().isoformat(timespec="seconds"),
                "entry_id": entry.entry_id,
                "user_id": entry.user_id_hex,
                "user_name": entry.user_name,
                "account_id": entry.account_id_hex,
                "title_id": entry.title_id,
                "game_name": entry.game_name,
                "save_type": entry.save_type,
                "platform": entry.platform,
                "source_path": entry.source_path,
                "expected_size": entry.size,
                "last_modified_time": entry.last_modified_time,
                "files": downloaded_files,
                "final_header": final_header_hex,
                str(entry.entry_id): {
                    "files": downloaded_files,
                    "final_header": final_header_hex,
                },
            }
            tmp_manifest = dest_dir / f"{BACKUP_MANIFEST_NAME}.tmp"
            tmp_manifest.write_text(
                json.dumps(manifest_doc, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_manifest, dest_dir / BACKUP_MANIFEST_NAME)

            completed_entries += 1
            report.backed_up.append(dest_dir)
            emit("file", entry, entry.game_name, force_emit=True)

        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    report.elapsed_seconds = time.monotonic() - started
    emit("done", None, "", force_emit=True)
    return report


# ---------------------------------------------------------------------------
# Respaldo de perfiles, avatares y datos de usuario (target_type = 0, ~9 MiB)
# ---------------------------------------------------------------------------

@dataclass
class ProfileBackupReport:
    snapshot_dir: Path
    entries_processed: int = 0
    files_saved: int = 0
    bytes_written: int = 0
    errors: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0


def _sanitize_absolute_posix_path(raw_path: str) -> PurePosixPath:
    parts = [
        sanitize_windows_component(p, fallback="item", max_len=160)
        for p in PurePosixPath(raw_path.lstrip("/")).parts
        if p not in ("", ".", "..", "/")
    ]
    if not parts:
        raise ValueError(f"Ruta inválida en perfil: {raw_path!r}")
    return PurePosixPath(*parts)


def backup_profiles_on_session(
    session: ReadOnlyMediaSession,
    backup_root: Path,
    *,
    console_id: str = "",
    on_log: Optional[Callable[[str], None]] = None,
) -> ProfileBackupReport:
    """
    Respalda 100 % en solo lectura:
      - metadata.db + registro de usuarios 0xB5 (user-registry.json)
      - Todas las entradas target_type = 0 (avatares, diccionarios IME y ajustes de perfil)
    Todo se guarda en Backups_PS5/_Consola/<ConsoleID>/.
    """
    from poc.dt_psk_client import recv_record

    if session._data is None or session.metadata_db_path is None:
        raise RuntimeError("La sesión de Data Transfer no está conectada.")

    log = on_log or (lambda msg: None)
    started = time.monotonic()
    cid = console_id or getattr(session, "host_id", "") or "PS5"
    snap_dir = capture_console_profile_snapshot(session, backup_root, cid, on_log=log)
    files_root = snap_dir / "files"
    files_root.mkdir(parents=True, exist_ok=True)

    report = ProfileBackupReport(snapshot_dir=snap_dir)
    manifest_entries: list[dict] = []

    with closing(sqlite3.connect(f"{session.metadata_db_path.as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            "SELECT id, path, actual_size FROM dir_entry_info_tbl WHERE target_type = 0 ORDER BY id"
        ).fetchall()

    for row in rows:
        entry_id = int(row["id"])
        entry_path = str(row["path"])
        sub = session._data.request(0xB2, struct.pack("<II", B2_TYPE_ENTRY, entry_id))
        result, _ = session._data.response(0xB2, sub)
        if result != 0:
            report.errors.append(f"Perfil entry {entry_id} ({entry_path}) rechazado: {result:#x}")
            continue

        entry_files: list[dict] = []
        final_header_hex = ""

        while True:
            header = recv_record(
                session._data.sock,
                session._data.recv_key,
                session._data.recv_nonce,
                session._data.recv_sequence,
            )
            session._data.recv_sequence += 1

            if len(header) != GFP5_HEADER_SIZE or struct.unpack_from("<I", header, 0)[0] != GFP5_MAGIC:
                raise ValueError(f"Cabecera GFP5 inválida en perfil ({len(header)} bytes)")
            if header[GFP5_FINAL_FLAG_OFFSET]:
                final_header_hex = header.hex()
                break

            mode = struct.unpack_from("<H", header, GFP5_MODE_OFFSET)[0]
            size = struct.unpack_from("<Q", header, GFP5_SIZE_OFFSET)[0]
            gfp5_mtime = struct.unpack_from("<Q", header, GFP5_MTIME_OFFSET)[0]
            source_path = header[GFP5_PATH_SLICE].split(b"\0", 1)[0].decode("utf-8", errors="replace")

            if mode and stat.S_ISDIR(mode):
                continue

            rel_posix = _sanitize_absolute_posix_path(source_path)
            dest = files_root.joinpath(*rel_posix.parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            partial = dest.with_name(dest.name + ".part")

            digest = hashlib.sha256()
            written = 0
            remaining = size
            try:
                with partial.open("wb") as out_stream:
                    while remaining > 0:
                        chunk = recv_record(
                            session._data.sock,
                            session._data.recv_key,
                            session._data.recv_nonce,
                            session._data.recv_sequence,
                        )
                        session._data.recv_sequence += 1
                        if len(chunk) > remaining:
                            chunk = chunk[:remaining]
                        out_stream.write(chunk)
                        digest.update(chunk)
                        n = len(chunk)
                        written += n
                        remaining -= n
                    out_stream.flush()
                os.replace(partial, dest)
            except BaseException:
                partial.unlink(missing_ok=True)
                raise

            if 0 < gfp5_mtime < (1 << 33):
                try:
                    os.utime(dest, (gfp5_mtime, gfp5_mtime))
                except OSError:
                    pass

            report.files_saved += 1
            report.bytes_written += written
            entry_files.append({
                "source_path": source_path,
                "relative_file": rel_posix.as_posix(),
                "size": size,
                "sha256": digest.hexdigest(),
            })

        report.entries_processed += 1
        manifest_entries.append({
            "entry_id": entry_id,
            "path": entry_path,
            "files": entry_files,
            "final_header": final_header_hex,
        })

    manifest_path = snap_dir / "profile-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "backed_up_at": datetime.now().isoformat(timespec="seconds"),
                "console_id": cid,
                "entries": manifest_entries,
            },
            indent=2,
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )
    report.elapsed_seconds = time.monotonic() - started
    return report



# ---------------------------------------------------------------------------
# Prueba directa del Paso 1 (offline y en vivo)
# ---------------------------------------------------------------------------


def _fmt_size(num_bytes: int) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def _find_default_db(data_dir: Path) -> Path:
    cache_dbs = sorted(
        (Path(data_dir).expanduser().resolve() / "cache").glob(
            "*/Transfer-Metadata/metadata.db"
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if cache_dbs:
        return cache_dbs[0]
    fallback = Path("probe_output") / "Transfer-Metadata" / "metadata.db"
    if fallback.is_file():
        return fallback
    raise FileNotFoundError(
        "No se encontró ningún metadata.db en caché; pásalo con --inspect-db."
    )


def _self_test_cli() -> None:
    p = argparse.ArgumentParser(
        description="Paso 1: Respaldo incremental de partidas y auditoría PS5 (read-only)."
    )
    p.add_argument(
        "--audit",
        action="store_true",
        help="Mostrar auditoría offline de almacenamiento desde metadata.db",
    )
    p.add_argument(
        "--inspect-db", type=Path, help="Listar partidas offline desde un metadata.db"
    )
    p.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    p.add_argument(
        "--config",
        type=Path,
        help="config.json o config.ini (opcional si ya configuraste settings.json)",
    )
    p.add_argument("--host", help="IP de la PS5 (opcional)")
    p.add_argument(
        "--game",
        action="append",
        help="Filtrar por TitleID o nombre de juego (repetible)",
    )
    p.add_argument(
        "--user", action="append", help="Filtrar por usuario o user_id hex (repetible)"
    )
    p.add_argument("--platform", choices=("all", "PS5", "PS4"), default="all")
    p.add_argument(
        "--out",
        type=Path,
        default=Path("Backups_PS5"),
        help="Carpeta destino de backups",
    )
    p.add_argument(
        "--keep-history",
        type=int,
        default=3,
        help="Versiones previas a conservar por juego (defecto: 3)",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Respaldar aunque la copia local esté actualizada",
    )
    p.add_argument("--garlic-dir", type=Path)
    args = p.parse_args()

    flt = SaveFilter(games=args.game, users=args.user, platform=args.platform)

    if args.audit:
        db = args.inspect_db or _find_default_db(args.data_dir)
        audit = build_storage_audit(db, args.garlic_dir)
        print(f"\n=== Auditoría de almacenamiento PS5 (offline: {db.name}) ===")
        print(
            f"  Juegos y apps  : {_fmt_size(audit.categories['apps']['bytes']):>12}  ({audit.categories['apps']['entries']} entradas)"
        )
        print(
            f"  Partidas (Save): {_fmt_size(audit.categories['saves']['bytes']):>12}  ({audit.categories['saves']['entries']} entradas)"
        )
        print(
            f"  Galería Media  : {_fmt_size(audit.categories['media']['bytes']):>12}  "
            f"({audit.media_summary['photos_count']} fotos, {audit.media_summary['videos_count']} videos)"
        )
        print(
            f"  Perfiles/Datos : {_fmt_size(audit.categories['profiles']['bytes']):>12}  ({audit.categories['profiles']['entries']} entradas)"
        )
        print(f"  TOTAL indexado : {_fmt_size(audit.total_bytes):>12}")

        if audit.saves_by_user:
            print("\nPartidas por usuario:")
            for u in audit.saves_by_user:
                print(
                    f"  - {u['user_name']} [{u['user_id_hex']}]: "
                    f"{u['ps5_saves']} PS5, {u['ps4_saves']} PS4 — {_fmt_size(u['bytes'])}"
                )
        if audit.top_apps:
            print("\nApps/Juegos instalados que más ocupan:")
            for app in audit.top_apps[:10]:
                print(
                    f"  - {app['title_id']:10} | {app['name'][:36]:36} | {_fmt_size(app['bytes']):>10}"
                )
        return

    if args.inspect_db:
        catalog = load_save_catalog(args.inspect_db, args.garlic_dir)
        selected = catalog.filter(flt)
        stats = count_local_saves_status(selected, args.out)
        print(
            f"\nPartidas encontradas: {stats['total']} ({_fmt_size(stats['total_bytes'])}) | "
            f"Actualizadas: {stats['synced']} | Desactualizadas: {stats['outdated']} | "
            f"Sin respaldo: {stats['missing']} ({_fmt_size(stats['pending_bytes'])})\n"
        )
        for e in selected[:40]:
            st = classify_local_backup(e, args.out)
            dt = (
                e.modified_dt.strftime("%Y-%m-%d %H:%M")
                if e.modified_dt
                else "----/--/-- --:--"
            )
            print(
                f"  [{st:8}] {e.platform:3} | {e.title_id:9} | {e.game_name[:30]:30} | "
                f"{e.user_name[:14]:14} | {dt} | {_fmt_size(e.size):>10}"
            )
        if len(selected) > 40:
            print(
                f"  ... y {len(selected) - 40} partidas más (usa --game, --user o --platform para filtrar)."
            )
        return

    # Prueba en vivo reutilizando settings.json ya guardado
    settings = load_app_settings(args.data_dir)
    oracle_cfg = (
        load_oracle_config(args.config) if args.config else settings.to_oracle_config()
    )

    # Reutilizar metadata.db en caché como identidad 0x91 si no hay prefix
    prior_meta = _find_default_db(args.data_dir)
    work_dir = Path(args.data_dir).expanduser().resolve() / "cache" / "SAVE_BACKUP"

    conn = ConnectionOptions(
        ps5_ip=args.host,
        oracle_config=oracle_cfg,
        prior_metadata=prior_meta,
        prefer_ipv6=settings.prefer_ipv6,
        garlic_dir=args.garlic_dir,
    )

    def _on_progress(ev: SaveProgress) -> None:
        if ev.phase == "file" and ev.entry is not None:
            spd = (
                f" ({ev.bytes_per_second / (1024 * 1024):.1f} MB/s)"
                if ev.bytes_per_second
                else ""
            )
            pct = (
                (ev.bytes_received / ev.bytes_total * 100.0)
                if ev.bytes_total
                else 100.0
            )
            print(
                f"\r  [{ev.completed_entries}/{ev.total_entries}] {pct:5.1f}%{spd} | {ev.current_filename[:45]:45}",
                end="",
                flush=True,
            )
        elif ev.phase == "skip" and ev.entry is not None:
            print(
                f"  [OMITIDA] {ev.entry.game_name} [{ev.entry.title_id}] (sin cambios)",
                flush=True,
            )
        elif ev.phase == "done":
            print("", flush=True)

    with ReadOnlyMediaSession(
        conn,
        work_dir,
        on_log=lambda m: print(f"[saves] {m}", flush=True),
    ) as session:
        assert session.metadata_db_path is not None
        catalog = load_save_catalog(session.metadata_db_path, args.garlic_dir)
        selected = catalog.filter(flt)
        print(f"[saves] Partidas a procesar: {len(selected)}")
        report = backup_saves_on_session(
            session,
            selected,
            args.out,
            force=args.force,
            keep_history=args.keep_history,
            console_id=session.host_id,
            on_log=lambda m: print(f"[saves] {m}", flush=True),
            on_progress=_on_progress,
        )

    avg = (
        (report.bytes_written / report.elapsed_seconds / (1024 * 1024))
        if report.elapsed_seconds > 0
        else 0.0
    )
    print(
        f"\n[FIN] Respaldadas: {len(report.backed_up)} ({_fmt_size(report.bytes_written)}) | "
        f"Sin cambios omitidas: {len(report.skipped_unchanged)} | "
        f"Archivadas en historial: {len(report.archived_previous)} | "
        f"Tiempo: {report.elapsed_seconds:.1f}s ({avg:.1f} MB/s)"
    )


if __name__ == "__main__":
    _self_test_cli()
