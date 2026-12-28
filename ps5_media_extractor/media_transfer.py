#!/usr/bin/env python3
"""
Fase 3: Motor de listado y descarga multimedia (100% SOLO LECTURA) para PS5 sin Jailbreak.

Protocolo verificado en hardware real (PS5 FW 14.42):
  - UDP 1006: SRCH / LAUNCH4 (descubrimiento y preparación)
  - TCP 1004: 0x91 (autorización) y 0x94 (DisconnectPS5, cierre limpio obligatorio)
  - TCP 1005: 0xA0(11) + 0xB2(1, 1) -> metadata.db (capture_info_tbl)
  - TCP 1005: 0xB2(4, primary_id)   -> stream GFP5 selectivo por captura/videoclip

GPL-3.0-or-later
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import sqlite3
import stat
import struct
import sys
import time
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Optional
from . import app_bundle_dir, is_compiled_app

from .oracle_relay import GarlicOracleRelay, OracleConfig, load_oracle_config

# ---------------------------------------------------------------------------
# Constantes de protocolo (verificadas en GarlicTransfer y sonda real en PS5)
# ---------------------------------------------------------------------------

GFP5_MAGIC = 0x35504647
GFP5_HEADER_SIZE = 1304
GFP5_MTIME_OFFSET = 0xD0
GFP5_SIZE_OFFSET = 240  # 0xF0
GFP5_MODE_OFFSET = 0x110
GFP5_FINAL_FLAG_OFFSET = 274
GFP5_PATH_SLICE = slice(276, 1300)

B2_TYPE_METADATA = 1
B2_TYPE_CAPTURE = 4  # Descubierto en Fase 2: solicita grupo por primary_id

AV_CONTENTS_PREFIX = "/user/av_contents"

FILE_TYPE_PHOTO = 1
FILE_TYPE_VIDEO = 2
FILE_TYPE_SDR_PHOTO = 8

TITLE_ID_RE = re.compile(r"^(?:PPSA|CUSA)[0-9]{5}$", re.IGNORECASE)
SYSTEM_APP_RE = re.compile(r"^NPXS[0-9]{5}$", re.IGNORECASE)
CAPTURE_TS_RE = re.compile(r"^(\d{8})_(\d{6})_")

WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
INVALID_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


# ---------------------------------------------------------------------------
# Utilidades de rutas y nombres seguros para Windows 11
# ---------------------------------------------------------------------------


def attach_garlic_repo(garlic_dir: Optional[Path] = None) -> Path:
    candidates = []
    
    if garlic_dir is None and is_compiled_app():
        bundled = app_bundle_dir() / "GarlicTransfer"
        if (bundled / "poc").is_dir():
            if str(bundled) not in sys.path:
                sys.path.insert(0, str(bundled))
            return bundled


    if garlic_dir:
        candidates.append(Path(garlic_dir).expanduser())
    here = Path(__file__).resolve().parent
    candidates.extend(
        [
            here.parent / "GarlicTransfer",
            here / "GarlicTransfer",
            Path.cwd() / "GarlicTransfer",
        ]
    )
    for cand in candidates:
        if (cand / "poc" / "dt_backend.py").is_file():
            resolved = str(cand.resolve())
            if resolved not in sys.path:
                sys.path.insert(0, resolved)
            return cand.resolve()
    raise FileNotFoundError(
        "No se encontró el repositorio GarlicTransfer (indícalo con garlic_dir)."
    )


def sanitize_windows_component(
    name: str, fallback: str = "Sin_Nombre", max_len: int = 120
) -> str:
    """Limpia un nombre de carpeta o archivo para que sea 100 % válido en Windows 11."""
    cleaned = INVALID_WIN_CHARS_RE.sub("_", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    stem = cleaned.split(".", 1)[0].upper()
    if stem in WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    if len(cleaned) > max_len:
        base, ext = os.path.splitext(cleaned)
        if ext and len(ext) < 16:
            cleaned = base[: max_len - len(ext)].rstrip(" .") + ext
        else:
            cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned or fallback


def normalize_capture_path(raw_path: str) -> str:
    """
    Normaliza una ruta proveniente de capture_info_tbl o de una cabecera GFP5
    a formato relativo a /user/av_contents (siempre empezando por '/').
    Ej: '/user/av_contents/photo/...' -> '/photo/...'
        '/photo/...'                  -> '/photo/...'
    """
    path = raw_path.replace("\\", "/").strip()
    if not path.startswith("/"):
        path = "/" + path
    if path.lower().startswith(AV_CONTENTS_PREFIX + "/"):
        path = path[len(AV_CONTENTS_PREFIX) :]
    return path


def parse_capture_datetime(filename: str) -> Optional[datetime]:
    match = CAPTURE_TS_RE.match(filename)
    if not match:
        return None
    try:
        return datetime.strptime(f"{match.group(1)}_{match.group(2)}", "%Y%m%d_%H%M%S")
    except ValueError:
        return None


def extract_title_id_from_path(norm_path: str) -> str:
    parts = [p for p in norm_path.split("/") if p]
    for part in parts:
        if TITLE_ID_RE.match(part):
            return part.upper()
    for part in parts:
        if SYSTEM_APP_RE.match(part):
            return part.upper()
    return "PS5_Sistema"


def extract_bucket_from_path(norm_path: str) -> str:
    parts = [p for p in norm_path.split("/") if p]
    return parts[-2] if len(parts) >= 2 else ""


# ---------------------------------------------------------------------------
# Modelos de datos (desacoplados de la UI)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MediaItem:
    primary_id: int
    norm_path: str
    filename: str
    kind: str  # 'photo' | 'video' | 'sdr_photo'
    file_type: int  # 1, 2 u 8
    size: int
    title_id: str
    game_name: str
    user_id: str
    captured_at: Optional[datetime]
    is_hdr: bool
    is_favorite: bool = False

    @property
    def category_folder(self) -> str:
        if self.kind == "video":
            return "Videos"
        if self.kind == "sdr_photo":
            return "Capturas_SDR"
        return "Capturas"

    def destination_path(self, output_root: Path, disambiguate: bool = False) -> Path:
        game_folder = sanitize_windows_component(
            self.game_name or self.title_id, fallback=self.title_id
        )
        safe_name = sanitize_windows_component(
            self.filename, fallback=f"media_{self.primary_id}"
        )
        if disambiguate:
            bucket = sanitize_windows_component(
                extract_bucket_from_path(self.norm_path), fallback=str(self.primary_id)
            )
            stem, ext = os.path.splitext(safe_name)
            safe_name = f"{stem}_{bucket}{ext}"
        return output_root / game_folder / self.category_folder / safe_name


@dataclass
class MediaFilter:
    media_type: str = "all"  # 'all' | 'photos' | 'videos'
    include_sdr: bool = False  # incluir copias SDR .jpg (file_type=8)
    favorites_only: bool = False
    games: Optional[list[str]] = (
        None  # TitleIDs o fragmentos de nombre (case-insensitive)
    )
    date_from: Optional[date] = None  # inclusivo
    date_to: Optional[date] = None  # inclusivo
    min_size: Optional[int] = None  # bytes
    max_size: Optional[int] = None  # bytes
    user_id: Optional[str] = None  # filtro opcional por user_id hex

    def matches(self, item: MediaItem) -> bool:
        if self.favorites_only and not item.is_favorite:
            return False
        if item.kind == "sdr_photo":
            if not self.include_sdr or self.media_type == "videos":
                return False
        elif self.media_type == "photos" and item.kind != "photo":
            return False
        elif self.media_type == "videos" and item.kind != "video":
            return False

        if self.games:
            needles = [g.strip().lower() for g in self.games if g.strip()]
            if needles:
                hay_id = item.title_id.lower()
                hay_name = item.game_name.lower()
                if not any(
                    n == hay_id or n in hay_id or n in hay_name for n in needles
                ):
                    return False

        if self.user_id and item.user_id.lower() != self.user_id.strip().lower():
            return False

        if self.date_from is not None:
            if item.captured_at is None or item.captured_at.date() < self.date_from:
                return False
        if self.date_to is not None:
            if item.captured_at is None or item.captured_at.date() > self.date_to:
                return False

        if self.min_size is not None and item.size < self.min_size:
            return False
        if self.max_size is not None and item.size > self.max_size:
            return False

        return True


@dataclass
class MediaCatalog:
    av_entry_id: int
    av_entry_path: str
    av_total_bytes: int
    items: list[MediaItem]
    group_wire_sizes: dict[int, int] = field(default_factory=dict)

    def filter(self, flt: MediaFilter) -> list[MediaItem]:
        return [item for item in self.items if flt.matches(item)]

    def group_by_game(self, items: Optional[Iterable[MediaItem]] = None) -> list[dict]:
        source = list(self.items if items is None else items)
        groups: dict[str, dict] = {}
        for it in source:
            g = groups.setdefault(
                it.title_id,
                {
                    "title_id": it.title_id,
                    "game_name": it.game_name,
                    "photos": 0,
                    "videos": 0,
                    "sdr_photos": 0,
                    "total_bytes": 0,
                },
            )
            if it.kind == "photo":
                g["photos"] += 1
            elif it.kind == "video":
                g["videos"] += 1
            elif it.kind == "sdr_photo":
                g["sdr_photos"] += 1
            g["total_bytes"] += it.size
        return sorted(
            groups.values(), key=lambda x: (-x["total_bytes"], x["game_name"].lower())
        )


@dataclass
class TransferProgress:
    phase: str  # 'file' | 'skip' | 'done'
    item: Optional[MediaItem]
    file_received: int
    file_total: int
    selected_completed_files: int
    selected_total_files: int
    selected_completed_bytes: int
    selected_total_bytes: int
    stream_bytes_total: int
    stream_bytes_seen: int
    bytes_per_second: Optional[float]
    eta_seconds: Optional[int]


@dataclass
class TransferReport:
    downloaded: list[Path] = field(default_factory=list)
    skipped_existing: list[Path] = field(default_factory=list)
    drained_auxiliary: int = 0
    errors: list[str] = field(default_factory=list)
    bytes_written: int = 0
    bytes_streamed: int = 0
    elapsed_seconds: float = 0.0


@dataclass
class ConnectionOptions:
    ps5_ip: Optional[str] = None
    oracle_config: Optional[OracleConfig] = None
    account_id: Optional[str] = None
    prefix_path: Optional[Path] = None
    prior_metadata: Optional[Path] = None
    prefer_ipv6: str = "auto"  # 'auto' | 'true' | 'false'
    interface: str = ""
    hardware: int = 0
    skip_launch: bool = False
    skip_power: bool = False
    max_retries: int = 2
    retry_delay_seconds: float = 5.0
    garlic_dir: Optional[Path] = None


# ---------------------------------------------------------------------------
# Resolución de nombres de juego (app_info_tbl + TSVs locales de GarlicTransfer)
# ---------------------------------------------------------------------------


class TitleResolver:
    def __init__(self, garlic_dir: Optional[Path] = None) -> None:
        self._titles: dict[str, str] = {}
        self._load_garlic_tsv_databases(garlic_dir)

    def _load_garlic_tsv_databases(self, garlic_dir: Optional[Path]) -> None:
        try:
            repo = attach_garlic_repo(garlic_dir)
        except FileNotFoundError:
            return
        data_dir = repo / "data"
        for filename in ("PS5_Titles.tsv", "PS4_Titles.tsv"):
            path = data_dir / filename
            if path.is_file():
                self._ingest_tsv_lines(
                    path.read_text(encoding="utf-8", errors="replace").splitlines()
                )
        gz_path = data_dir / "titles.tsv.gz"
        if gz_path.is_file():
            try:
                with gzip.open(
                    gz_path, "rt", encoding="utf-8", errors="replace"
                ) as handle:
                    self._ingest_tsv_lines(handle)
            except OSError:
                pass

    def _ingest_tsv_lines(self, lines: Iterable[str]) -> None:
        for raw in lines:
            line = raw.strip()
            if not line or "\t" not in line:
                continue
            cols = [c.strip() for c in line.split("\t")]
            tid = ""
            name = ""
            for idx, col in enumerate(cols):
                if TITLE_ID_RE.match(col):
                    tid = col.upper()
                    for candidate in cols[idx + 1 :]:
                        if (
                            candidate
                            and not TITLE_ID_RE.match(candidate)
                            and candidate.upper()
                            not in ("PS4", "PS5", "EU", "US", "JP", "AS")
                        ):
                            name = candidate
                            break
                    break
            if tid and name and tid not in self._titles:
                self._titles[tid] = name

    def merge_app_info(self, db: sqlite3.Connection) -> None:
        try:
            rows = db.execute(
                "SELECT title_id, title_name FROM app_info_tbl"
            ).fetchall()
        except sqlite3.OperationalError:
            return
        for tid, name in rows:
            if tid and name:
                self._titles[str(tid).strip().upper()] = str(name).strip()

    def resolve(self, title_id: str) -> str:
        tid = title_id.upper()
        if tid in self._titles:
            return self._titles[tid]
        if tid == "PS5_SISTEMA" or SYSTEM_APP_RE.match(tid):
            return "PS5 Sistema"
        return tid


# ---------------------------------------------------------------------------
# Lectura offline del catálogo multimedia (metadata.db)
# ---------------------------------------------------------------------------


def _parse_favorite_flag(raw_json: Optional[str]) -> bool:
    if not raw_json:
        return False
    try:
        data = json.loads(raw_json)
    except (ValueError, TypeError):
        return False
    if not isinstance(data, dict):
        return False
    fav = data.get("favoriteDate")
    if isinstance(fav, bool):
        return fav
    if isinstance(fav, (int, float)):
        return fav > 0
    if isinstance(fav, str):
        s = fav.strip()
        if not s or s == "0":
            return False
        try:
            return float(s) > 0
        except ValueError:
            return True
    return False


def load_media_catalog(
    metadata_db_path: Path, garlic_dir: Optional[Path] = None
) -> MediaCatalog:
    db_path = Path(metadata_db_path).expanduser().resolve()
    if not db_path.is_file():
        raise FileNotFoundError(f"metadata.db no encontrado en: {db_path}")

    resolver = TitleResolver(garlic_dir)
    uri = f"{db_path.as_uri()}?mode=ro"

    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        resolver.merge_app_info(db)

        av_row = db.execute(
            "SELECT id, path, actual_size FROM dir_entry_info_tbl "
            "WHERE target_type = 2 AND path = '/user/av_contents/' LIMIT 1"
        ).fetchone()
        if av_row is None:
            av_row = db.execute(
                "SELECT id, path, actual_size FROM dir_entry_info_tbl "
                "WHERE target_type = 2 AND path LIKE '%/av_contents%' "
                "ORDER BY actual_size DESC LIMIT 1"
            ).fetchone()

        av_entry_id = int(av_row["id"]) if av_row is not None else 0
        av_entry_path = (
            str(av_row["path"]) if av_row is not None else "/user/av_contents/"
        )
        av_total_bytes = int(av_row["actual_size"]) if av_row is not None else 0

        # Tamaño total en red por primary_id (incluyendo .dat/.meta/thumbnail) para ETA preciso
        group_wire_sizes: dict[int, int] = {
            int(r["primary_id"]): int(r["total_bytes"])
            for r in db.execute(
                "SELECT primary_id, COALESCE(SUM(size), 0) AS total_bytes "
                "FROM capture_info_tbl WHERE excluded_flag = 0 GROUP BY primary_id"
            ).fetchall()
        }

        capture_cols = {
            str(r["name"])
            for r in db.execute("PRAGMA table_info(capture_info_tbl)").fetchall()
        }
        has_json = "json_data" in capture_cols
        json_col = "json_data" if has_json else "NULL AS json_data"

        rows = db.execute(
            f"SELECT primary_id, path, user_id, size, file_type, content_type, {json_col} "
            "FROM capture_info_tbl "
            "WHERE excluded_flag = 0 AND file_type IN (?, ?, ?) "
            "ORDER BY primary_id, file_type",
            (FILE_TYPE_PHOTO, FILE_TYPE_VIDEO, FILE_TYPE_SDR_PHOTO),
        ).fetchall()

    items: list[MediaItem] = []
    for row in rows:
        ftype = int(row["file_type"])
        norm_path = normalize_capture_path(str(row["path"]))
        filename = PurePosixPath(norm_path).name
        if not filename:
            continue
        if ftype == FILE_TYPE_PHOTO:
            kind = "photo"
        elif ftype == FILE_TYPE_VIDEO:
            kind = "video"
        elif ftype == FILE_TYPE_SDR_PHOTO:
            kind = "sdr_photo"
        else:
            continue

        title_id = extract_title_id_from_path(norm_path)
        game_name = resolver.resolve(title_id)
        ext = PurePosixPath(filename).suffix.lower()
        is_hdr = ext == ".jxr" or (kind == "video" and ext == ".webm")
        raw_json = row["json_data"] if has_json else None

        items.append(
            MediaItem(
                primary_id=int(row["primary_id"]),
                norm_path=norm_path,
                filename=filename,
                kind=kind,
                file_type=ftype,
                size=int(row["size"]),
                title_id=title_id,
                game_name=game_name,
                user_id=str(row["user_id"] or "").lower(),
                captured_at=parse_capture_datetime(filename),
                is_hdr=is_hdr,
                is_favorite=_parse_favorite_flag(raw_json),
            )
        )

    return MediaCatalog(
        av_entry_id=av_entry_id,
        av_entry_path=av_entry_path,
        av_total_bytes=av_total_bytes or sum(group_wire_sizes.values()),
        items=items,
        group_wire_sizes=group_wire_sizes,
    )


def build_destination_map(
    items: Iterable[MediaItem], output_root: Path
) -> dict[str, tuple[MediaItem, Path]]:
    """
    Construye un mapa norm_path -> (MediaItem, ruta_destino_windows),
    resolviendo cualquier colisión de nombre dentro del mismo juego/categoría.
    """
    output_root = Path(output_root).expanduser().resolve()
    item_list = list(items)
    initial_paths: dict[str, int] = {}
    for item in item_list:
        key = str(item.destination_path(output_root, disambiguate=False)).casefold()
        initial_paths[key] = initial_paths.get(key, 0) + 1

    mapping: dict[str, tuple[MediaItem, Path]] = {}
    for item in item_list:
        candidate = item.destination_path(output_root, disambiguate=False)
        if initial_paths[str(candidate).casefold()] > 1:
            candidate = item.destination_path(output_root, disambiguate=True)
        mapping[item.norm_path] = (item, candidate)
    return mapping


# ---------------------------------------------------------------------------
# Sesión read-only de Data Transfer (context manager con cierre limpio 0x94)
# ---------------------------------------------------------------------------


class ReadOnlyMediaSession:
    """
    Gestiona una sesión 100 % SOLO LECTURA con la PS5:
      - Abre canal de comandos (1004) y solicita autorización 0x91.
      - Abre canal de datos (1005) y descarga metadata.db.
      - Descarga selectivamente por primary_id mediante 0xB2(4, primary_id).
      - En __exit__, SIEMPRE cierra el canal de datos y envía DisconnectPS5 (0x94).
    """

    def __init__(
        self,
        options: ConnectionOptions,
        work_dir: Path,
        *,
        on_log: Optional[Callable[[str], None]] = None,
        on_power_prompt: Optional[Callable[[], None]] = None,
    ) -> None:
        self.options = options
        self.work_dir = Path(work_dir).expanduser().resolve()
        self.on_log = on_log or (lambda msg: None)
        self.on_power_prompt = on_power_prompt or (
            lambda: self.on_log(
                "ACCIÓN REQUERIDA: Pulsa brevemente el botón de encendido de la PS5 hasta oír 1 pitido y suéltalo."
            )
        )
        self._relay: Optional[GarlicOracleRelay] = None
        self._command = None
        self._data = None
        self._session_opened = False
        self.metadata_db_path: Optional[Path] = None
        self.catalog: Optional[MediaCatalog] = None
        self.ps5_ip: str = ""
        self.host_id: str = ""
        self.protocol_version: int = 0
        self.firmware_version: int = 0

    def __enter__(self) -> "ReadOnlyMediaSession":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def connect(self) -> MediaCatalog:
        attach_garlic_repo(self.options.garlic_dir)
        from poc.dt_backend import (
            approval_rejection,
            build_power_request_body,
            channel_host,
            discovery_host_id,
            hardware_id,
            open_data_channel,
            power_request_prefix,
            resolve_transfer_network,
        )
        from poc.dt_discovery import discover
        from poc.dt_download import (
            DtChannel,
            discovery_versions,
            download_metadata,
            launch_console,
        )
        from poc.dt_layout import metadata_file

        if self.options.oracle_config is None:
            raise ValueError(
                "ConnectionOptions.oracle_config es obligatorio para conectar."
            )

        self.work_dir.mkdir(parents=True, exist_ok=True)

        # 1. Descubrimiento de PS5 si no se indicó IP
        ps5_ip = self.options.ps5_ip
        if not ps5_ip:
            self.on_log("Buscando PS5 en la red local (UDP 1006)...")
            consoles = discover("255.255.255.255", 3.0)
            if not consoles:
                raise RuntimeError("No se encontró ninguna PS5 en la red local.")
            if len(consoles) > 1:
                found_ips = ", ".join(f"{c['name']} ({c['host']})" for c in consoles)
                raise RuntimeError(
                    f"Se encontraron múltiples PS5 ({found_ips}); especifica --host."
                )
            ps5_ip = consoles[0]["host"]
            self.on_log(
                f"PS5 encontrada: {consoles[0]['name']} ({ps5_ip}) FW={consoles[0]['firmware']}"
            )
        self.ps5_ip = ps5_ip

        # 2. Relay del oráculo (remoto GarlicSaves o local LAN)
        self._relay = GarlicOracleRelay(self.options.oracle_config, log=self.on_log)
        self._relay.start()

        try:
            # 3. Red y DDP SRCH + LAUNCH4
            pref_ipv6: object = self.options.prefer_ipv6
            if pref_ipv6 == "true":
                pref_ipv6 = True
            elif pref_ipv6 == "false":
                pref_ipv6 = False

            net_opts = resolve_transfer_network(
                {
                    "clientHost": ps5_ip,
                    "preferIpv6": pref_ipv6,
                    "interface": self.options.interface or "",
                    "hardware": self.options.hardware,
                }
            )

            self.on_log(f"Consultando DDP (SRCH + LAUNCH4) en {ps5_ip}...")
            ddp_response = launch_console(ps5_ip, skip_launch=self.options.skip_launch)
            host = channel_host(
                ps5_ip,
                net_opts.get("interface", ""),
                ddp_response,
                bool(net_opts.get("preferIpv6", False)),
            )
            self.protocol_version, self.firmware_version = discovery_versions(
                ddp_response
            )
            host_id_hex = discovery_host_id(ddp_response)
            self.host_id = host_id_hex.upper()
            hw_id = hardware_id(net_opts, ddp_response)
            self.on_log(
                f"Canal {'IPv6' if ':' in host else 'IPv4'} | "
                f"Proto={self.protocol_version:#x} | FW={self.firmware_version:#x} | HW={hw_id}"
            )

            # 4. Autorización 0x91 (canal 1004)
            if not self.options.skip_power:
                prefix_file = (
                    self.options.prefix_path
                    if (self.options.prefix_path and self.options.prefix_path.is_file())
                    else None
                )
                prefix = power_request_prefix(
                    self.options.account_id,
                    self.options.prior_metadata,
                    prefix_file,
                )
                if prefix is None:
                    raise RuntimeError(
                        "Falta identidad para autorizar la sesión 0x91 (account_id, prefix_path o prior_metadata)."
                    )
                body = build_power_request_body(
                    self.firmware_version, hw_id, host_id_hex, prefix
                )
                self.on_log("Abriendo canal de comandos (1004) y derivando llaves...")
                self._command = DtChannel(
                    host,
                    1004,
                    self._relay.host,
                    self._relay.port,
                    version=self.protocol_version,
                )
                sub = self._command.request(0x91, body)
                result, _ = self._command.response(0x91, sub)
                if result == 33:
                    self.on_power_prompt()
                    result, _ = self._command.response(0x91, sub)
                if result != 0:
                    msg, _ = approval_rejection(
                        result,
                        prefix,
                        {
                            "approvalPrefixPath": (
                                str(prefix_file) if prefix_file else ""
                            ),
                            "accountId": self.options.account_id or "",
                        },
                    )
                    raise RuntimeError(msg)
                self._session_opened = True
                self.on_log("Sesión Data Transfer autorizada (solo lectura).")

            # 5. Canal de datos (1005) y descarga de metadata.db
            self.on_log(
                "Abriendo canal de datos (1005) y descargando catálogo metadata.db..."
            )
            self._data = open_data_channel(
                host, ps5_ip, self._relay.host, self._relay.port, self.protocol_version
            )
            download_metadata(self._data, self.work_dir)
            self.metadata_db_path = metadata_file(self.work_dir)
            self.catalog = load_media_catalog(
                self.metadata_db_path, self.options.garlic_dir
            )
            return self.catalog

        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Cierre limpio garantizado: cierra canal 1005, envía DisconnectPS5 (0x94) en 1004 y detiene el relay."""
        if self._data is not None:
            try:
                self._data.close()
            except OSError:
                pass
            self._data = None

        if self._command is not None:
            if self._session_opened:
                try:
                    from poc.dt_backend import disconnect_console

                    self.on_log("Enviando DisconnectPS5 (0x94) para cierre limpio...")
                    disconnect_console(self._command)
                except BaseException as exc:
                    self.on_log(f"Aviso al enviar DisconnectPS5 (0x94): {exc}")
                finally:
                    self._session_opened = False
            try:
                self._command.close()
            except OSError:
                pass
            self._command = None

        if self._relay is not None:
            self._relay.stop()
            self._relay = None

    def stream_download_selected(
        self,
        selected_items: list[MediaItem],
        output_root: Path,
        *,
        overwrite: bool = False,
        verify_sha256: bool = True,
        on_progress: Optional[Callable[[TransferProgress], None]] = None,
    ) -> TransferReport:
        """
        Descarga selectivamente cada captura/video mediante 0xB2(4, primary_id):
          - Si todos los archivos elegidos de un primary_id ya existen en disco con tamaño
            exacto (y overwrite=False), NO envía ninguna petición de red para ese primary_id.
          - Los archivos seleccionados se escriben en streaming directo a '.part', se valida
            el tamaño, se renombran atómicamente y se conserva la fecha original (0xD0).
          - Los archivos auxiliares del grupo (.dat, .meta, .ext, thumbnails) se drenan
            sin escribir en disco ni acumularse en RAM.
        """
        from poc.dt_psk_client import recv_record

        if self._data is None or self.catalog is None:
            raise RuntimeError("La sesión no está conectada.")

        report = TransferReport()
        started = time.monotonic()

        if not selected_items:
            return report

        dest_map = build_destination_map(selected_items, output_root)
        selected_total_files = len(dest_map)
        selected_total_bytes = sum(item.size for item, _ in dest_map.values())

        # Agrupar por primary_id preservando el orden
        groups: OrderedDict[int, dict[str, tuple[MediaItem, Path]]] = OrderedDict()
        for norm_path, pair in dest_map.items():
            pid = pair[0].primary_id
            groups.setdefault(pid, {})[norm_path] = pair

        # Separar grupos ya completos en disco vs. pendientes por descargar
        pending_groups: list[tuple[int, dict[str, tuple[MediaItem, Path]]]] = []
        completed_files = 0
        completed_bytes = 0

        for pid, group_targets in groups.items():
            if not overwrite and all(
                dest.is_file() and dest.stat().st_size == item.size
                for item, dest in group_targets.values()
            ):
                for item, dest in group_targets.values():
                    completed_files += 1
                    completed_bytes += item.size
                    report.skipped_existing.append(dest)
                    if on_progress is not None:
                        on_progress(
                            TransferProgress(
                                phase="skip",
                                item=item,
                                file_received=item.size,
                                file_total=item.size,
                                selected_completed_files=completed_files,
                                selected_total_files=selected_total_files,
                                selected_completed_bytes=completed_bytes,
                                selected_total_bytes=selected_total_bytes,
                                stream_bytes_total=0,
                                stream_bytes_seen=0,
                                bytes_per_second=None,
                                eta_seconds=None,
                            )
                        )
            else:
                pending_groups.append((pid, group_targets))

        if not pending_groups:
            report.elapsed_seconds = time.monotonic() - started
            self.on_log(
                f"Todos los archivos seleccionados ({len(report.skipped_existing)}) ya existen íntegros en disco."
            )
            if on_progress is not None:
                on_progress(
                    TransferProgress(
                        phase="done",
                        item=None,
                        file_received=0,
                        file_total=0,
                        selected_completed_files=completed_files,
                        selected_total_files=selected_total_files,
                        selected_completed_bytes=completed_bytes,
                        selected_total_bytes=selected_total_bytes,
                        stream_bytes_total=0,
                        stream_bytes_seen=0,
                        bytes_per_second=None,
                        eta_seconds=0,
                    )
                )
            return report

        stream_total_bytes = sum(
            self.catalog.group_wire_sizes.get(
                pid, sum(it.size for it, _ in targets.values())
            )
            for pid, targets in pending_groups
        )
        stream_bytes_seen = 0
        rate_window_start = time.monotonic()
        rate_window_bytes = 0
        last_emit = 0.0

        def emit_progress(
            phase: str,
            item: Optional[MediaItem],
            file_received: int,
            file_total: int,
            force: bool = False,
        ) -> None:
            nonlocal last_emit
            if on_progress is None:
                return
            now = time.monotonic()
            if not force and (now - last_emit) < 0.2:
                return
            last_emit = now
            elapsed = now - rate_window_start
            bps = (
                (rate_window_bytes / elapsed)
                if elapsed >= 0.3 and rate_window_bytes > 0
                else None
            )
            remaining_stream = max(0, stream_total_bytes - stream_bytes_seen)
            eta = int(remaining_stream / bps) if (bps and bps > 0) else None
            on_progress(
                TransferProgress(
                    phase=phase,
                    item=item,
                    file_received=file_received,
                    file_total=file_total,
                    selected_completed_files=completed_files,
                    selected_total_files=selected_total_files,
                    selected_completed_bytes=completed_bytes
                    + (file_received if phase == "file" else 0),
                    selected_total_bytes=selected_total_bytes,
                    stream_bytes_total=stream_total_bytes,
                    stream_bytes_seen=stream_bytes_seen,
                    bytes_per_second=bps,
                    eta_seconds=eta,
                )
            )

        # Solicitar cada captura/videoclip pendiente con 0xB2(4, primary_id)
        for pid, group_targets in pending_groups:
            sub = self._data.request(0xB2, struct.pack("<II", B2_TYPE_CAPTURE, pid))
            result, _ = self._data.response(0xB2, sub)
            if result != 0:
                msg = f"La PS5 rechazó 0xB2(4, {pid}) con código {result:#x}"
                report.errors.append(msg)
                self.on_log(f"Aviso: {msg}")
                continue

            while True:
                header = recv_record(
                    self._data.sock,
                    self._data.recv_key,
                    self._data.recv_nonce,
                    self._data.recv_sequence,
                )
                self._data.recv_sequence += 1

                if (
                    len(header) != GFP5_HEADER_SIZE
                    or struct.unpack_from("<I", header, 0)[0] != GFP5_MAGIC
                ):
                    raise ValueError(f"Cabecera GFP5 inválida ({len(header)} bytes)")

                file_id = struct.unpack_from("<I", header, 4)[0]
                if file_id != pid:
                    raise ValueError(
                        f"primary_id inesperado en GFP5: {file_id} != {pid}"
                    )

                if header[GFP5_FINAL_FLAG_OFFSET]:
                    break

                mode = struct.unpack_from("<H", header, GFP5_MODE_OFFSET)[0]
                size = struct.unpack_from("<Q", header, GFP5_SIZE_OFFSET)[0]
                gfp5_mtime = struct.unpack_from("<Q", header, GFP5_MTIME_OFFSET)[0]
                raw_source_path = (
                    header[GFP5_PATH_SLICE]
                    .split(b"\0", 1)[0]
                    .decode("utf-8", errors="replace")
                )

                # Protección: un directorio en GFP5 trae 0 bytes de cuerpo
                if mode and stat.S_ISDIR(mode):
                    continue

                norm_path = normalize_capture_path(raw_source_path)
                target = group_targets.get(norm_path)

                # Archivo auxiliar del grupo (.dat, .meta, .ext, thumbnail o SDR no elegido) -> drenar
                if target is None:
                    remaining = size
                    while remaining > 0:
                        chunk = recv_record(
                            self._data.sock,
                            self._data.recv_key,
                            self._data.recv_nonce,
                            self._data.recv_sequence,
                        )
                        self._data.recv_sequence += 1
                        take = min(len(chunk), remaining)
                        remaining -= take
                        stream_bytes_seen += take
                        rate_window_bytes += take
                    report.drained_auxiliary += 1
                    continue

                item, dest_path = target

                # Si este archivo concreto del grupo ya existe íntegro (caso de grupo multi-archivo con SDR)
                if (
                    not overwrite
                    and dest_path.is_file()
                    and dest_path.stat().st_size == size
                ):
                    remaining = size
                    while remaining > 0:
                        chunk = recv_record(
                            self._data.sock,
                            self._data.recv_key,
                            self._data.recv_nonce,
                            self._data.recv_sequence,
                        )
                        self._data.recv_sequence += 1
                        take = min(len(chunk), remaining)
                        remaining -= take
                        stream_bytes_seen += take
                        rate_window_bytes += take
                    completed_files += 1
                    completed_bytes += size
                    report.skipped_existing.append(dest_path)
                    emit_progress("skip", item, size, size, force=True)
                    continue

                # Descarga en streaming por bloques directo a disco (.part -> os.replace atómico)
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                partial_path = dest_path.with_name(dest_path.name + ".part")
                digest = hashlib.sha256() if verify_sha256 else None
                written = 0
                remaining = size

                emit_progress("file", item, 0, size, force=True)
                try:
                    with partial_path.open("wb") as out_stream:
                        while remaining > 0:
                            chunk = recv_record(
                                self._data.sock,
                                self._data.recv_key,
                                self._data.recv_nonce,
                                self._data.recv_sequence,
                            )
                            self._data.recv_sequence += 1
                            if len(chunk) > remaining:
                                chunk = chunk[:remaining]
                            out_stream.write(chunk)
                            if digest is not None:
                                digest.update(chunk)
                            n = len(chunk)
                            written += n
                            remaining -= n
                            stream_bytes_seen += n
                            rate_window_bytes += n
                            emit_progress("file", item, written, size)
                        out_stream.flush()

                    if written != size or partial_path.stat().st_size != size:
                        raise IOError(
                            f"Tamaño inconsistente para {dest_path.name}: {written} != {size}"
                        )

                    os.replace(partial_path, dest_path)

                    mtime = _resolve_file_timestamp(gfp5_mtime, item.captured_at)
                    if mtime is not None:
                        try:
                            os.utime(dest_path, (mtime, mtime))
                        except OSError:
                            pass

                    completed_files += 1
                    completed_bytes += size
                    report.downloaded.append(dest_path)
                    report.bytes_written += written
                    emit_progress("file", item, size, size, force=True)

                except BaseException:
                    try:
                        partial_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise

        report.bytes_streamed = stream_bytes_seen
        report.elapsed_seconds = time.monotonic() - started
        emit_progress("done", None, 0, 0, force=True)
        return report


def _resolve_file_timestamp(
    gfp5_mtime: int, captured_at: Optional[datetime]
) -> Optional[float]:
    if 0 < gfp5_mtime < (1 << 33):
        return float(gfp5_mtime)
    if captured_at is not None:
        return captured_at.timestamp()
    return None


# ---------------------------------------------------------------------------
# Función de alto nivel con reintentos (para CLI / GUI)
# ---------------------------------------------------------------------------


def download_media_with_retries(
    conn_options: ConnectionOptions,
    media_filter: MediaFilter,
    output_root: Path,
    work_dir: Path,
    *,
    overwrite: bool = False,
    on_log: Optional[Callable[[str], None]] = None,
    on_power_prompt: Optional[Callable[[], None]] = None,
    on_progress: Optional[Callable[[TransferProgress], None]] = None,
) -> tuple[MediaCatalog, list[MediaItem], TransferReport]:
    """
    Ejecuta la descarga selectiva con reintentos ante cortes de red transitorios.
    Los primary_id ya guardados íntegros en disco se omiten sin tráfico en el reintento.
    """
    log = on_log or (lambda msg: None)
    attempts = max(1, conn_options.max_retries + 1)
    last_exc: Optional[BaseException] = None

    for attempt in range(1, attempts + 1):
        try:
            with ReadOnlyMediaSession(
                conn_options,
                work_dir,
                on_log=log,
                on_power_prompt=on_power_prompt,
            ) as session:
                assert session.catalog is not None
                selected = session.catalog.filter(media_filter)
                report = session.stream_download_selected(
                    selected,
                    output_root,
                    overwrite=overwrite,
                    on_progress=on_progress,
                )
                return session.catalog, selected, report
        except (EOFError, ConnectionError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt >= attempts:
                raise
            log(
                f"Corte de red en intento {attempt}/{attempts} ({exc}). "
                f"Reintentando en {conn_options.retry_delay_seconds:.0f}s..."
            )
            time.sleep(conn_options.retry_delay_seconds)

    assert last_exc is not None
    raise last_exc


# ---------------------------------------------------------------------------
# Prueba directa del motor (Fase 3)
# ---------------------------------------------------------------------------


def _format_size(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def _parse_iso_date(text: Optional[str]) -> Optional[date]:
    return date.fromisoformat(text) if text else None


def _self_test_cli() -> None:
    p = argparse.ArgumentParser(
        description="Prueba directa del motor Fase 3 (media_transfer.py)."
    )
    p.add_argument(
        "--inspect-db",
        type=Path,
        help="Listar y probar filtros offline sobre un metadata.db",
    )
    p.add_argument(
        "--config",
        type=Path,
        help="Ruta a config.json (SaveGarage) o config.ini (GarlicTransfer)",
    )
    p.add_argument(
        "--local-oracle", action="store_true", help="Usar oráculo local en LAN"
    )
    p.add_argument("--oracle-host", help="IP del oráculo local")
    p.add_argument("--oracle-port", type=int, help="Puerto del oráculo local")
    p.add_argument("--host", help="IP de la PS5 (opcional)")
    p.add_argument("--account-id", help="PSN Account ID decimal")
    p.add_argument(
        "--prefix-file", type=Path, help="Archivo pairing.prefix de 32 bytes"
    )
    p.add_argument(
        "--prior-metadata",
        type=Path,
        help="metadata.db previo para extraer identidad 0x91",
    )
    p.add_argument("--garlic-dir", type=Path, help="Ruta al repo GarlicTransfer")
    p.add_argument("--type", choices=("all", "photos", "videos"), default="all")
    p.add_argument(
        "--include-sdr",
        action="store_true",
        help="Incluir copias SDR (.jpg) de fotos HDR",
    )
    p.add_argument(
        "--game",
        action="append",
        help="Filtrar por TitleID o parte del nombre (repetible)",
    )
    p.add_argument("--date-from", help="Fecha inicio YYYY-MM-DD")
    p.add_argument("--date-to", help="Fecha fin YYYY-MM-DD")
    p.add_argument(
        "--out", type=Path, default=Path("Descargas_PS5"), help="Carpeta destino"
    )
    p.add_argument(
        "--work-dir",
        type=Path,
        default=Path("probe_output"),
        help="Carpeta temporal para metadata.db",
    )
    p.add_argument(
        "--overwrite", action="store_true", help="Sobrescribir archivos existentes"
    )
    args = p.parse_args()

    flt = MediaFilter(
        media_type=args.type,
        include_sdr=args.include_sdr,
        games=args.game,
        date_from=_parse_iso_date(args.date_from),
        date_to=_parse_iso_date(args.date_to),
    )

    if args.inspect_db:
        catalog = load_media_catalog(args.inspect_db, args.garlic_dir)
        selected = catalog.filter(flt)
        print(
            f"Catálogo multimedia: {len(catalog.items)} ítems totales | Filtro: {len(selected)} ({_format_size(sum(i.size for i in selected))})\n"
        )
        for g in catalog.group_by_game(selected):
            print(
                f"  {g['title_id']:10} | {g['game_name'][:38]:38} | "
                f"Fotos: {g['photos']:3d} | Videos: {g['videos']:2d} | {_format_size(g['total_bytes'])}"
            )
        return

    oracle_cfg = load_oracle_config(
        args.config,
        local_host=args.oracle_host,
        local_port=args.oracle_port,
        force_local=args.local_oracle,
    )
    conn_opts = ConnectionOptions(
        ps5_ip=args.host,
        oracle_config=oracle_cfg,
        account_id=args.account_id,
        prefix_path=args.prefix_file,
        prior_metadata=args.prior_metadata,
        garlic_dir=args.garlic_dir,
    )

    def _progress(ev: TransferProgress) -> None:
        if (
            ev.phase == "file"
            and ev.item is not None
            and ev.file_received == ev.file_total
        ):
            speed = (
                f" ({ev.bytes_per_second / (1024 * 1024):.1f} MB/s)"
                if ev.bytes_per_second
                else ""
            )
            print(
                f"  [OK {ev.selected_completed_files}/{ev.selected_total_files}] "
                f"{ev.item.game_name} -> {ev.item.filename} ({_format_size(ev.file_total)}){speed}",
                flush=True,
            )
        elif ev.phase == "skip" and ev.item is not None:
            print(
                f"  [SKIP {ev.selected_completed_files}/{ev.selected_total_files}] "
                f"{ev.item.filename} (ya existe)",
                flush=True,
            )

    try:
        _, _, report = download_media_with_retries(
            conn_opts,
            flt,
            args.out,
            args.work_dir,
            overwrite=args.overwrite,
            on_log=lambda m: print(f"[media] {m}", flush=True),
            on_progress=_progress,
        )
        avg = (
            (report.bytes_streamed / report.elapsed_seconds / (1024 * 1024))
            if report.elapsed_seconds > 0
            else 0.0
        )
        print(
            f"\n[FIN] Descargados: {len(report.downloaded)} ({_format_size(report.bytes_written)}) | "
            f"Omitidos: {len(report.skipped_existing)} | Auxiliares drenados: {report.drained_auxiliary} | "
            f"Tiempo: {report.elapsed_seconds:.1f}s ({avg:.1f} MB/s)"
        )
    except KeyboardInterrupt:
        print(
            "\n[media] Descarga cancelada por el usuario (sesión cerrada limpiamente).",
            flush=True,
        )


if __name__ == "__main__":
    _self_test_cli()
