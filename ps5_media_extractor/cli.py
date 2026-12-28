#!/usr/bin/env python3
"""
Paso 2 (Suite Completa): Hub Unificado e Interfaz CLI para PS5 (100 % SOLO LECTURA).

Uso principal para cualquier usuario (asistente completo en una sola sesión):
    python -m ps5_media_extractor

Subcomandos directos (opcionales):
    python -m ps5_media_extractor setup
    python -m ps5_media_extractor audit
    python -m ps5_media_extractor list [--favorites]
    python -m ps5_media_extractor download [--favorites] [filtros...]
    python -m ps5_media_extractor saves [--game ...] [--user ...] [--platform PS5|PS4]
    python -m ps5_media_extractor pair

GPL-3.0-or-later
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import webbrowser
import ipaddress
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Iterable, Optional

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
    verify_garlicsaves_account,
)
from .media_transfer import (
    ConnectionOptions,
    MediaCatalog,
    MediaFilter,
    MediaItem,
    ReadOnlyMediaSession,
    TransferProgress,
    TransferReport,
    attach_garlic_repo,
    build_destination_map,
    download_media_with_retries,
    load_media_catalog,
)
from .oracle_relay import (
    DEFAULT_SERVER_URL,
    GarlicOracleRelay,
    OracleConfig,
    load_oracle_config,
)
from .save_backup import (
    ProfileBackupReport,
    SaveBackupReport,
    SaveCatalog,
    SaveEntry,
    SaveFilter,
    SaveProgress,
    StorageAudit,
    backup_profiles_on_session,
    backup_saves_on_session,
    build_storage_audit,
    classify_local_backup,
    count_local_saves_status,
    load_save_catalog,
)

SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?i?b?)?\s*$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Utilidades de consola (UTF-8 + ANSI en Windows 11) y formato
# ---------------------------------------------------------------------------


def configure_console() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except OSError:
            pass
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:
            pass


def format_size(num_bytes: int) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def format_eta(seconds: Optional[int]) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours:d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def parse_size_bytes(text: Optional[str]) -> Optional[int]:
    if not text or not text.strip():
        return None
    match = SIZE_RE.match(text)
    if not match:
        raise ValueError(f"Tamaño inválido: {text!r} (ejemplos: 500K, 10M, 1.5G)")
    value = float(match.group(1))
    unit = (match.group(2) or "").lower()
    multipliers = {
        "": 1,
        "b": 1,
        "k": 1024,
        "kb": 1024,
        "kib": 1024,
        "m": 1024**2,
        "mb": 1024**2,
        "mib": 1024**2,
        "g": 1024**3,
        "gb": 1024**3,
        "gib": 1024**3,
        "t": 1024**4,
        "tb": 1024**4,
        "tib": 1024**4,
    }
    return int(value * multipliers[unit])


def parse_iso_date(text: Optional[str]) -> Optional[date]:
    if not text or not text.strip():
        return None
    return date.fromisoformat(text.strip())


def count_local_status(
    items: Iterable[MediaItem], output_root: Path
) -> tuple[int, int, int, int]:
    """Devuelve (total_archivos, existentes_integros, bytes_pendientes, bytes_totales)."""
    dest_map = build_destination_map(items, output_root)
    total_files = len(dest_map)
    existing_files = 0
    pending_bytes = 0
    total_bytes = 0
    for item, dest in dest_map.values():
        total_bytes += item.size
        if dest.is_file() and dest.stat().st_size == item.size:
            existing_files += 1
        else:
            pending_bytes += item.size
    return total_files, existing_files, pending_bytes, total_bytes


# ---------------------------------------------------------------------------
# Barra de progreso unificada (Galería Multimedia + Partidas Guardadas)
# ---------------------------------------------------------------------------


class TerminalProgressBar:
    def __init__(self) -> None:
        self._active = False
        self._last_len = 0

    def log(self, message: str) -> None:
        self.clear_line()
        print(f"  {message}", flush=True)

    def clear_line(self) -> None:
        if self._active:
            sys.stdout.write("\r" + (" " * self._last_len) + "\r")
            sys.stdout.flush()
            self._active = False
            self._last_len = 0

    def _render(
        self,
        ratio: float,
        counts: str,
        bps: Optional[float],
        eta_seconds: Optional[int],
        label: str,
    ) -> None:
        width = max(60, shutil.get_terminal_size((100, 24)).columns)
        bar_w = 22
        clamped = max(0.0, min(1.0, ratio))
        filled = int(round(clamped * bar_w))
        bar = "█" * filled + "░" * (bar_w - filled)
        pct = clamped * 100.0
        speed_txt = f"{bps / (1024 * 1024):5.1f} MB/s" if bps else "  --.- MB/s"
        eta_txt = format_eta(eta_seconds)

        prefix = f" [{bar}] {pct:5.1f}% | {counts} | {speed_txt} | ETA {eta_txt} | "
        avail = max(8, width - len(prefix) - 1)
        if len(label) > avail:
            label = "…" + label[-(avail - 1) :]
        line = (prefix + label)[: width - 1]

        pad = max(0, self._last_len - len(line))
        sys.stdout.write("\r" + line + (" " * pad))
        sys.stdout.flush()
        self._active = True
        self._last_len = len(line)

    def update(self, ev: TransferProgress) -> None:
        if ev.phase == "done":
            self.clear_line()
            return
        if ev.phase == "skip" and ev.stream_bytes_total == 0:
            return
        ratio = (
            ev.stream_bytes_seen / ev.stream_bytes_total
            if ev.stream_bytes_total > 0
            else (
                ev.selected_completed_files / ev.selected_total_files
                if ev.selected_total_files
                else 1.0
            )
        )
        fname = ev.item.filename if ev.item is not None else ""
        self._render(
            ratio,
            f"{ev.selected_completed_files}/{ev.selected_total_files}",
            ev.bytes_per_second,
            ev.eta_seconds,
            fname,
        )

    def update_save(self, ev: SaveProgress) -> None:
        if ev.phase == "done":
            self.clear_line()
            return
        if ev.phase == "skip" and ev.bytes_total == 0:
            return
        ratio = (
            ev.bytes_received / ev.bytes_total
            if ev.bytes_total > 0
            else (ev.completed_entries / ev.total_entries if ev.total_entries else 1.0)
        )
        self._render(
            ratio,
            f"{ev.completed_entries}/{ev.total_entries}",
            ev.bytes_per_second,
            ev.eta_seconds,
            ev.current_filename,
        )


# ---------------------------------------------------------------------------
# Tablas, auditoría y resúmenes
# ---------------------------------------------------------------------------


def print_games_table(
    catalog: MediaCatalog, items: list[MediaItem], output_root: Path
) -> list[dict]:
    groups = catalog.group_by_game(items)
    if not groups:
        print("\nNo hay elementos multimedia que coincidan con el filtro.")
        return []

    by_title: dict[str, list[MediaItem]] = {}
    for it in items:
        by_title.setdefault(it.title_id, []).append(it)

    print(
        "\n #   TitleID    Juego                                  Fotos  Videos  En PC      Tamaño"
    )
    print("-" * 92)
    for idx, g in enumerate(groups, 1):
        g_items = by_title.get(g["title_id"], [])
        tot_f, exist_f, _, _ = count_local_status(g_items, output_root)
        name = g["game_name"]
        if len(name) > 36:
            name = name[:35] + "…"
        local_col = f"{exist_f}/{tot_f}"
        print(
            f"{idx:2d}   {g['title_id']:9}  {name:36}  "
            f"{g['photos']:5d}  {g['videos']:6d}  {local_col:9}  {format_size(g['total_bytes']):>10}"
        )
    tot_all, exist_all, pend_bytes, tot_bytes = count_local_status(items, output_root)
    print("-" * 92)
    print(
        f"Total: {tot_all} archivos ({format_size(tot_bytes)}) | "
        f"Ya en PC: {exist_all} | Nuevos: {tot_all - exist_all} ({format_size(pend_bytes)})\n"
    )
    return groups


def print_saves_table(
    entries: list[SaveEntry], backup_root: Path, limit: Optional[int] = 40
) -> list[SaveEntry]:
    if not entries:
        print("\nNo hay partidas guardadas que coincidan con el filtro.")
        return []

    shown = entries if (limit is None or len(entries) <= limit) else entries[:limit]
    print(
        "\n  #  Estado    Plat TitleID    Juego                           Usuario         Modificado       Tamaño"
    )
    print("-" * 105)
    for idx, e in enumerate(shown, 1):
        st = classify_local_backup(e, backup_root)
        tag = {"synced": "OK      ", "outdated": "CAMBIÓ  ", "missing": "NUEVA   "}[st]
        gname = e.game_name[:30] + ("…" if len(e.game_name) > 30 else "")
        uname = e.user_name[:14] + ("…" if len(e.user_name) > 14 else "")
        dt = (
            e.modified_dt.strftime("%Y-%m-%d %H:%M")
            if e.modified_dt
            else "----/--/-- --:--"
        )
        print(
            f"{idx:3d}  {tag}  {e.platform:4} {e.title_id:9}  {gname:31} "
            f"{uname:15} {dt:16} {format_size(e.size):>10}"
        )
    if len(entries) > len(shown):
        print(
            f"  ... y {len(entries) - len(shown)} partidas más (escribe nombre/TitleID o filtra por usuario)."
        )
    stats = count_local_saves_status(entries, backup_root)
    print("-" * 105)
    print(
        f"Total: {stats['total']} ({format_size(stats['total_bytes'])}) | "
        f"Al día: {stats['synced']} | Modificadas: {stats['outdated']} | "
        f"Sin copia: {stats['missing']} ({format_size(stats['pending_bytes'])})\n"
    )
    return shown


def print_storage_audit(audit: StorageAudit, source_label: str) -> None:
    print(f"\n============================================================")
    print(f"  AUDITORÍA DE ALMACENAMIENTO PS5 ({source_label})")
    print(f"============================================================")
    print(
        f"  Juegos y apps  : {format_size(audit.categories['apps']['bytes']):>12}  ({audit.categories['apps']['entries']} entradas)"
    )
    print(
        f"  Partidas (Save): {format_size(audit.categories['saves']['bytes']):>12}  ({audit.categories['saves']['entries']} entradas)"
    )
    print(
        f"  Galería Media  : {format_size(audit.categories['media']['bytes']):>12}  "
        f"({audit.media_summary['photos_count']} fotos, {audit.media_summary['videos_count']} videos)"
    )
    print(
        f"  Perfiles/Datos : {format_size(audit.categories['profiles']['bytes']):>12}  ({audit.categories['profiles']['entries']} entradas)"
    )
    print(f"  TOTAL indexado : {format_size(audit.total_bytes):>12}")

    if audit.saves_by_user:
        print("\nPartidas guardadas por usuario:")
        for u in audit.saves_by_user:
            print(
                f"  - {u['user_name']} [{u['user_id_hex']}]: "
                f"{u['ps5_saves']} PS5, {u['ps4_saves']} PS4 — {format_size(u['bytes'])}"
            )
    if audit.top_apps:
        print("\nTop 10 juegos/apps que más ocupan:")
        for app in audit.top_apps[:10]:
            print(
                f"  - {app['title_id']:10} | {app['name'][:36]:36} | {format_size(app['bytes']):>10}"
            )
    print("")


def print_transfer_summary(report: TransferReport, output_root: Path) -> None:
    avg_mb = (
        (report.bytes_streamed / report.elapsed_seconds) / (1024 * 1024)
        if report.elapsed_seconds > 0 and report.bytes_streamed > 0
        else 0.0
    )
    print("\n=== Resumen de descarga multimedia ===")
    print(f"  Carpeta destino : {output_root.resolve()}")
    print(
        f"  Descargados     : {len(report.downloaded)} archivos ({format_size(report.bytes_written)})"
    )
    print(f"  Omitidos (PC)   : {len(report.skipped_existing)} archivos ya íntegros")
    if avg_mb > 0:
        print(
            f"  Tiempo / Vel.   : {report.elapsed_seconds:.1f} s ({avg_mb:.1f} MB/s promedio)"
        )
    else:
        print(f"  Tiempo          : {report.elapsed_seconds:.1f} s")
    if report.errors:
        print(f"  Avisos ({len(report.errors)}):")
        for err in report.errors:
            print(f"    - {err}")


def print_save_backup_summary(report: SaveBackupReport, backup_root: Path) -> None:
    avg_mb = (
        (report.bytes_written / report.elapsed_seconds) / (1024 * 1024)
        if report.elapsed_seconds > 0 and report.bytes_written > 0
        else 0.0
    )
    print("\n=== Resumen de respaldo de partidas ===")
    print(f"  Carpeta destino : {backup_root.resolve()}")
    print(
        f"  Respaldadas     : {len(report.backed_up)} partidas ({format_size(report.bytes_written)})"
    )
    print(f"  Sin cambios     : {len(report.skipped_unchanged)} omitidas (0 B de red)")
    print(
        f"  Historial (.zip): {len(report.archived_previous)} versiones anteriores archivadas"
    )
    if avg_mb > 0:
        print(
            f"  Tiempo / Vel.   : {report.elapsed_seconds:.1f} s ({avg_mb:.1f} MB/s promedio)"
        )
    else:
        print(f"  Tiempo          : {report.elapsed_seconds:.1f} s")
    if report.errors:
        print(f"  Avisos ({len(report.errors)}):")
        for err in report.errors:
            print(f"    - {err}")


def print_profile_backup_summary(report: ProfileBackupReport) -> None:
    print("\n=== Resumen de respaldo de perfiles y consola ===")
    print(f"  Carpeta destino : {report.snapshot_dir}")
    print(f"  Entradas leídas : {report.entries_processed}")
    print(
        f"  Archivos        : {report.files_saved} ({format_size(report.bytes_written)})"
    )
    print(
        f"  Incluye         : metadata.db + user-registry.json (0xB5) + avatares/diccionarios"
    )
    print(f"  Tiempo          : {report.elapsed_seconds:.1f} s")
    if report.errors:
        print(f"  Avisos ({len(report.errors)}):")
        for err in report.errors[:10]:
            print(f"    - {err}")


def parse_index_selection(raw: str, max_len: int) -> Optional[list[int]]:
    """Devuelve índices 0-based si toda la entrada son números/rangos (ej. '1,3,5-7'), o None si es texto."""
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    if not tokens or not all(re.fullmatch(r"\d+(?:-\d+)?", t) for t in tokens):
        return None
    indices: list[int] = []
    for tok in tokens:
        if "-" in tok:
            a, b = (int(x) for x in tok.split("-", 1))
            if a > b:
                a, b = b, a
            for n in range(a, b + 1):
                if 1 <= n <= max_len:
                    indices.append(n - 1)
        else:
            n = int(tok)
            if 1 <= n <= max_len:
                indices.append(n - 1)
    if not indices:
        raise ValueError(f"Ningún número está entre 1 y {max_len}.")
    return list(dict.fromkeys(indices))


def parse_game_selection(raw: str, groups: list[dict]) -> Optional[list[str]]:
    text = raw.strip()
    if not text or text.lower() in ("all", "todo", "todos", "*"):
        return None
    idxs = parse_index_selection(text, len(groups))
    if idxs is not None:
        return [groups[i]["title_id"] for i in idxs]
    return [t.strip() for t in text.split(",") if t.strip()]


# ---------------------------------------------------------------------------
# Paso 1: Asistente de configuración inicial (solo 1.ª vez o con 'setup')
# ---------------------------------------------------------------------------


def run_setup_wizard(
    data_dir: Path, current: Optional[AppSettings] = None
) -> AppSettings:
    settings = current if current is not None else load_app_settings(data_dir)
    external = detect_external_configs()

    print("\n=== Configuración inicial de PS5 DirectLAN ===")
    print(
        "Para conectar a una PS5 sin Jailbreak en modo solo lectura se derivan llaves"
    )
    print(
        "de sesión de Data Transfer (usando GarlicSaves o un oráculo local en LAN).\n"
    )

    options: list[tuple[str, str, Optional[dict]]] = []
    for ext in external:
        user_note = (
            f" (usuario: {ext['authorized_user']})"
            if ext.get("authorized_user")
            else ""
        )
        options.append(
            (
                f"Importar credenciales detectadas de {ext['label']}{user_note}",
                "import",
                ext,
            )
        )
    options.append(
        (
            "Vincular cuenta de GarlicSaves en el navegador (Recomendado - Sin Jailbreak)",
            "device_auth",
            None,
        )
    )
    options.append(
        ("Pegar una workerKey de GarlicSaves manualmente", "manual_key", None)
    )
    options.append(
        (
            "Usar Oráculo Local en LAN (requiere otra PS5 con Jailbreak)",
            "local_oracle",
            None,
        )
    )

    for idx, (label, _, _) in enumerate(options, 1):
        default_tag = " [Enter]" if idx == 1 else ""
        print(f"  [{idx}] {label}{default_tag}")

    while True:
        raw = input(f"\nElige una opción [1-{len(options)}] (Enter=1): ").strip() or "1"
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            _, action, payload = options[int(raw) - 1]
            break
        print("  Opción no válida.")

    if action == "import" and payload is not None:
        settings.use_remote_oracle = True
        settings.worker_key = payload["worker_key"]
        settings.installation_id = payload.get("installation_id", "")
        settings.authorized_user = payload.get("authorized_user", "")
        settings.server_url = payload.get("server_url") or DEFAULT_SERVER_URL
        settings.proxy_url = payload.get("proxy_url", "")
        print(f"  [OK] Credenciales importadas desde: {payload['path']}")

    elif action == "device_auth":
        server = (
            input(f"Servidor GarlicSaves (Enter={DEFAULT_SERVER_URL}): ").strip()
            or DEFAULT_SERVER_URL
        )

        def _on_code(user_code: str, uri: str, expires_in: Optional[int]) -> None:
            mins = f" (~{max(1, round(expires_in / 60))} min)" if expires_in else ""
            print("\n  --- Vinculación de dispositivo en GarlicSaves ---")
            print(f"  1. Abre esta página: {uri}")
            print(f"  2. Inicia sesión e introduce este código: {user_code}{mins}")
            print("  Esperando confirmación automática...\n")
            try:
                webbrowser.open(uri)
            except Exception:
                pass

        creds = authorize_garlicsaves_device(server_url=server, on_pending=_on_code)
        settings.use_remote_oracle = True
        settings.server_url = server
        settings.worker_key = creds["worker_key"]
        settings.installation_id = creds["installation_id"]
        settings.authorized_user = creds["authorized_user"]
        user_txt = f" ({settings.authorized_user})" if settings.authorized_user else ""
        print(f"  [OK] Dispositivo autorizado correctamente{user_txt}.")

    elif action == "manual_key":
        key = input("Pega tu workerKey de GarlicSaves: ").strip()
        if not key:
            raise ValueError("La workerKey no puede estar vacía.")
        settings.use_remote_oracle = True
        settings.worker_key = key
        settings.server_url = (
            input(f"Servidor (Enter={DEFAULT_SERVER_URL}): ").strip()
            or DEFAULT_SERVER_URL
        )
        info = verify_garlicsaves_account(
            server_url=settings.server_url, worker_key=key
        )
        if info.get("state") == "rejected":
            raise ValueError("GarlicSaves rechazó esa workerKey.")
        if info.get("username"):
            settings.authorized_user = info["username"]
            print(f"  [OK] Clave válida (usuario: {settings.authorized_user}).")

    elif action == "local_oracle":
        settings.use_remote_oracle = False
        host = input(
            f"IP del oráculo local en LAN (Enter={settings.oracle_host}): "
        ).strip()
        port_s = input(
            f"Puerto del oráculo local (Enter={settings.oracle_port}): "
        ).strip()
        if host:
            settings.oracle_host = host
        if port_s:
            settings.oracle_port = int(port_s)

    current_out = settings.output_dir or str(DEFAULT_OUT_DIR)
    new_out = input(
        f"\nCarpeta para Galería Multimedia (Enter={current_out}): "
    ).strip()
    if new_out:
        settings.output_dir = new_out

    current_bak = settings.backup_dir or str(DEFAULT_BACKUP_DIR)
    new_bak = input(
        f"Carpeta para Copias de Seguridad de Partidas/Perfiles (Enter={current_bak}): "
    ).strip()
    if new_bak:
        settings.backup_dir = new_bak

    settings.configured = True
    saved = save_app_settings(settings, data_dir)
    print(f"[OK] Configuración guardada en: {saved}\n")
    return settings


# ---------------------------------------------------------------------------
# Paso 2: Descubrimiento y emparejamiento de consola
# ---------------------------------------------------------------------------


def _collect_ipv4_broadcasts() -> list[str]:
    """Obtiene las direcciones broadcast dirigidas (ej. 192.168.1.255) de todas las interfaces IPv4 activas."""
    targets: list[str] = ["255.255.255.255"]
    try:
        import psutil
        import socket

        stats = psutil.net_if_stats()
        for iface, addrs in psutil.net_if_addrs().items():
            if iface in stats and not stats[iface].isup:
                continue
            for addr in addrs:
                if (
                    addr.family != socket.AF_INET
                    or not addr.address
                    or not addr.netmask
                ):
                    continue
                if addr.address.startswith(("127.", "169.254.")):
                    continue
                try:
                    net = ipaddress.IPv4Interface(
                        f"{addr.address}/{addr.netmask}"
                    ).network
                    bcast = str(net.broadcast_address)
                    if bcast not in targets:
                        targets.append(bcast)
                except ValueError:
                    continue
    except Exception:
        pass
    return targets


def discover_ps5_consoles(data_dir: Path, garlic_dir: Optional[Path]) -> list[dict]:
    """
    Escanea en paralelo:
      1) Broadcast global + broadcasts dirigidos de todas las subredes IPv4 activas.
      2) Unicast directo a cualquier IP de PS5 recordada en settings.json.
    """
    attach_garlic_repo(garlic_dir)
    from poc.dt_discovery import discover, discover_routes

    settings = load_app_settings(data_dir)
    remembered_ips = [
        str(info.get("host", "")).strip()
        for info in (settings.known_consoles or {}).values()
        if isinstance(info, dict) and info.get("host")
    ]
    broadcasts = _collect_ipv4_broadcasts()

    found_raw: list[dict] = []
    with ThreadPoolExecutor(max_workers=max(2, len(broadcasts) + 1)) as pool:
        futures = [pool.submit(discover, bcast, 2.0) for bcast in broadcasts]
        if remembered_ips:
            futures.append(
                pool.submit(discover_routes, [("", ip) for ip in remembered_ips], 1.5)
            )
        for fut in futures:
            try:
                found_raw.extend(fut.result() or [])
            except Exception:
                continue

    # Deduplicar por hostId (o IP)
    dedup: dict[str, dict] = {}
    for c in found_raw:
        key = str(c.get("hostId") or c.get("host") or "").upper()
        if key and key not in dedup:
            dedup[key] = c
    return list(dedup.values())


def _remember_console(data_dir: Path, console: dict) -> None:
    host_id = str(console.get("hostId") or "").upper()
    host_ip = str(console.get("host") or "").strip()
    if not host_id or not host_ip:
        return
    settings = load_app_settings(data_dir)
    known = dict(settings.known_consoles or {})
    known[host_id] = {
        "name": str(console.get("name") or host_id),
        "host": host_ip,
        "firmware": str(console.get("firmware") or ""),
    }
    settings.known_consoles = known
    save_app_settings(settings, data_dir)


def select_ps5_console(data_dir: Path, garlic_dir: Optional[Path]) -> Optional[dict]:
    attach_garlic_repo(garlic_dir)
    from poc.dt_discovery import discover, discover_routes

    while True:
        print(
            "\n[Paso 1/3] Buscando consolas PS5 encendidas en tu red local (UDP 1006)..."
        )
        consoles = discover_ps5_consoles(data_dir, garlic_dir)

        if consoles:
            print("\nConsolas encontradas:")
            for idx, c in enumerate(consoles, 1):
                cid = c.get("hostId", "")
                paired = (
                    (
                        pairing_prefix_path(data_dir, cid).is_file()
                        or console_cached_metadata(data_dir, cid).is_file()
                    )
                    if cid
                    else False
                )
                badge = "Recordada" if paired else "Primera vez"
                print(
                    f"  [{idx}] {c['name']}  |  IP: {c['host']}  |  FW: {c['firmware']}  |  [{badge}]"
                )
        else:
            print("  No se detectó ninguna PS5 automáticamente.")
            print(
                "  Asegúrate de que tu PS5 esté encendida en el menú principal y en la misma red."
            )

        print(
            "\n  [r] Volver a buscar   [m] Escribir IP manual   [a] Auditoría offline   [c] Configuración   [q] Salir"
        )
        default_hint = " (Enter=1)" if len(consoles) == 1 else ""
        choice = input(f"Elige una consola u opción{default_hint}: ").strip()

        if not choice and len(consoles) == 1:
            chosen = consoles[0]
            _remember_console(data_dir, chosen)
            return chosen
        if choice.lower() in ("q", "quit", "salir"):
            return None
        if choice.lower() == "r":
            continue
        if choice.lower() == "c":
            return {"_action": "setup"}
        if choice.lower() == "a":
            return {"_action": "audit"}
        if choice.lower() == "m":
            ip = input("  Introduce la IP local de tu PS5 (ej. 192.168.1.1): ").strip()
            if not ip:
                continue
            print(f"  Consultando {ip}...")
            found = discover_routes([("", ip)], 3.0)
            if not found:
                print(
                    f"  No hubo respuesta DDP en {ip}. Revisa la IP o el firewall de Windows."
                )
                continue
            chosen = found[0]
            _remember_console(data_dir, chosen)
            return chosen
        if choice.isdigit() and 1 <= int(choice) <= len(consoles):
            chosen = consoles[int(choice) - 1]
            _remember_console(data_dir, chosen)
            return chosen
        print("  Selección no válida.")


def ensure_console_identity(
    console: dict,
    oracle_cfg: OracleConfig,
    data_dir: Path,
    garlic_dir: Optional[Path],
) -> tuple[Optional[Path], Optional[Path]]:
    host_id = str(console.get("hostId") or "").upper()
    p_path = pairing_prefix_path(data_dir, host_id)
    if p_path.is_file():
        return p_path, None

    cached_db = console_cached_metadata(data_dir, host_id)
    if cached_db.is_file():
        return None, cached_db

    existing_dbs = detect_existing_metadata_dbs(data_dir, host_id)
    print(f"\n[Paso 2/3] Primera conexión con {console['name']} ({console['host']}).")
    print("Tu PS5 requiere vincularse una única vez (después quedará recordada).\n")

    print("  [1] Emparejar desde el menú de la PS5 (Recomendado)")
    print(
        "  [2] Introducir PSN Account ID en decimal (se guarda solo como hash SHA-256)"
    )
    if existing_dbs:
        print(f"  [3] Reutilizar catálogo previo detectado ({existing_dbs[0].name})")

    while True:
        raw = input("\nElige método [Enter=1]: ").strip() or "1"
        if raw == "1":
            attach_garlic_repo(garlic_dir)
            from poc.dt_pair import pair as run_pairing

            print("\n  --- Emparejamiento (100 % solo lectura) ---")
            print(
                "  1. Si Windows Firewall pregunta por Python, pulsa 'Permitir acceso' en red privada."
            )
            print(
                "  2. En tu PS5 ve a: Ajustes -> Sistema -> Software del sistema -> Transferencia de datos."
            )
            print("  3. Selecciona 'GarlicTransfer Pairing' en la lista.\n")

            with GarlicOracleRelay(
                oracle_cfg, log=lambda m: print(f"  {m}", flush=True)
            ) as relay:
                run_pairing(
                    {
                        "ps5Ip": console["host"],
                        "hostId": console["hostId"],
                        "systemVersion": console["firmware"],
                        "oracleHost": relay.host,
                        "oraclePort": relay.port,
                        "prefixPath": str(p_path),
                        "duration": 600,
                    }
                )
            print(f"\n  [OK] Consola emparejada y guardada en: {p_path}")
            return p_path, None

        if raw == "2":
            acc = input("  PSN Account ID decimal: ").strip()
            try:
                save_account_id_as_prefix(acc, p_path)
                print(f"  [OK] Identidad guardada de forma privada en: {p_path}")
                return p_path, None
            except ValueError as exc:
                print(f"  Error: {exc}")
                continue

        if raw == "3" and existing_dbs:
            return None, existing_dbs[0]

        print("  Opción no válida.")


# ---------------------------------------------------------------------------
# Submenú A: Galería Multimedia (con soporte de Favoritos)
# ---------------------------------------------------------------------------


def prompt_advanced_media_filter(
    catalog: MediaCatalog, output_root: Path
) -> Optional[MediaFilter]:
    base_items = catalog.filter(MediaFilter(include_sdr=False))
    groups = print_games_table(catalog, base_items, output_root)
    if not groups:
        return None

    while True:
        raw_games = input(
            "Juegos (ej: 1,3,5-7 | nombre/TitleID | Enter='all' todos | 'q' cancelar): "
        ).strip()
        if raw_games.lower() in ("q", "quit", "salir"):
            return None
        try:
            games = parse_game_selection(raw_games, groups)
            break
        except ValueError as exc:
            print(f"  Entrada inválida: {exc}")

    type_choice = input(
        "Tipo [1=Todo, 2=Solo Fotos, 3=Solo Videos] (Enter=1): "
    ).strip()
    media_type = {"2": "photos", "3": "videos"}.get(type_choice, "all")

    fav_choice = (
        input("¿Solo elementos marcados como Favoritos en la PS5? [s/N]: ")
        .strip()
        .lower()
    )
    favorites_only = fav_choice in ("s", "si", "sí", "y", "yes")

    include_sdr = False
    if media_type != "videos":
        sdr_choice = (
            input("¿Incluir también copias SDR (.jpg) de fotos HDR? [s/N]: ")
            .strip()
            .lower()
        )
        include_sdr = sdr_choice in ("s", "si", "sí", "y", "yes")

    while True:
        try:
            date_from = parse_iso_date(
                input("Fecha desde YYYY-MM-DD (Enter=sin límite): ")
            )
            date_to = parse_iso_date(
                input("Fecha hasta YYYY-MM-DD (Enter=sin límite): ")
            )
            min_size = parse_size_bytes(
                input("Tamaño mínimo ej. 5M (Enter=sin límite): ")
            )
            max_size = parse_size_bytes(
                input("Tamaño máximo ej. 500M (Enter=sin límite): ")
            )
            break
        except ValueError as exc:
            print(f"  Error en filtro: {exc}. Intenta de nuevo.")

    return MediaFilter(
        media_type=media_type,
        include_sdr=include_sdr,
        favorites_only=favorites_only,
        games=games,
        date_from=date_from,
        date_to=date_to,
        min_size=min_size,
        max_size=max_size,
    )


def run_media_submenu(
    session: ReadOnlyMediaSession,
    output_root: Path,
    bar: TerminalProgressBar,
    overwrite_default: bool = False,
) -> None:
    assert session.catalog is not None
    catalog = session.catalog

    while True:
        all_media = catalog.filter(MediaFilter(include_sdr=False))
        fav_media = catalog.filter(MediaFilter(include_sdr=False, favorites_only=True))
        photos_n = sum(1 for i in all_media if i.kind == "photo")
        videos_n = sum(1 for i in all_media if i.kind == "video")
        tot_f, exist_f, pend_bytes, tot_bytes = count_local_status(
            all_media, output_root
        )
        pend_f = tot_f - exist_f
        fav_tot, fav_exist, fav_pend_b, _ = count_local_status(fav_media, output_root)

        print("\n------------------------------------------------------------")
        print("  GALERÍA MULTIMEDIA (Fotos 4K/HDR y Videos)")
        print("------------------------------------------------------------")
        print(f"  Destino   : {output_root.resolve()}")
        print(
            f"  En PS5    : {tot_f} archivos ({photos_n} fotos, {videos_n} videos) — {format_size(tot_bytes)}"
        )
        print(f"  Ya en PC  : {exist_f} | Nuevos: {pend_f} ({format_size(pend_bytes)})")
        print(
            f"  Favoritos : {fav_tot} archivos ({fav_tot - fav_exist} nuevos, {format_size(fav_pend_b)})"
        )
        print("------------------------------------------------------------")
        print("  [1] Descargar TODO lo nuevo (calidad original 4K/HDR) [Enter]")
        print("  [2] Descargar solo FAVORITOS nuevos")
        print("  [3] Elegir por juego")
        print("  [4] Filtros avanzados (fotos/videos, fechas, tamaño, SDR)")
        print("  [5] Volver al Hub Principal")
        print("------------------------------------------------------------")

        choice = input("Elige una opción [1-5] (Enter=1): ").strip() or "1"
        if choice in ("5", "b", "q", "volver"):
            return

        selected: list[MediaItem] = []
        if choice == "1":
            selected = all_media
        elif choice == "2":
            selected = fav_media
        elif choice == "3":
            groups = print_games_table(catalog, all_media, output_root)
            if not groups:
                continue
            raw = input(
                "Números o nombres de juegos (ej: 1,3,5-7 | Enter=cancelar): "
            ).strip()
            if not raw:
                continue
            try:
                games = parse_game_selection(raw, groups)
            except ValueError as exc:
                print(f"  Entrada inválida: {exc}")
                continue
            selected = catalog.filter(MediaFilter(games=games, include_sdr=False))
        elif choice == "4":
            flt = prompt_advanced_media_filter(catalog, output_root)
            if flt is None:
                continue
            selected = catalog.filter(flt)
        else:
            print("  Opción no válida.")
            continue

        if not selected:
            print("\n  Ningún archivo coincide con la selección.")
            continue

        sel_tot, sel_exist, sel_pend_b, sel_tot_b = count_local_status(
            selected, output_root
        )
        sel_pend = sel_tot - sel_exist
        print(
            f"\n  Selección: {sel_tot} archivos ({format_size(sel_tot_b)}) | "
            f"Ya en PC: {sel_exist} | Por descargar: {sel_pend} ({format_size(sel_pend_b)})"
        )

        overwrite_now = overwrite_default
        if sel_pend == 0 and not overwrite_now:
            ans = (
                input(
                    "  Todos estos archivos ya están descargados. ¿Sobrescribirlos? [s/N]: "
                )
                .strip()
                .lower()
            )
            if ans not in ("s", "si", "sí", "y", "yes"):
                continue
            overwrite_now = True
        else:
            confirm = input("  ¿Iniciar descarga ahora? [S/n]: ").strip().lower()
            if confirm in ("n", "no"):
                continue

        print("")
        report = session.stream_download_selected(
            selected,
            output_root,
            overwrite=overwrite_now,
            on_progress=bar.update,
        )
        bar.clear_line()
        print_transfer_summary(report, output_root)


# ---------------------------------------------------------------------------
# Submenú B: Copias de Seguridad Incrementales de Partidas (PS5 / PS4)
# ---------------------------------------------------------------------------


def run_saves_submenu(
    session: ReadOnlyMediaSession,
    save_catalog: SaveCatalog,
    backup_root: Path,
    console_id: str,
    keep_history: int,
    bar: TerminalProgressBar,
) -> None:
    while True:
        stats = count_local_saves_status(save_catalog.entries, backup_root)
        print("\n------------------------------------------------------------")
        print("  COPIAS DE SEGURIDAD DE PARTIDAS (PS5 y PS4 — Incremental)")
        print("------------------------------------------------------------")
        print(f"  Destino     : {backup_root.resolve()}")
        print(
            f"  En PS5      : {stats['total']} partidas ({format_size(stats['total_bytes'])})"
        )
        print(
            f"  Al día      : {stats['synced']} | Modificadas: {stats['outdated']} | "
            f"Sin copia: {stats['missing']} ({format_size(stats['pending_bytes'])})"
        )
        print(
            f"  Historial   : conserva hasta {keep_history} versiones previas en _Historial/*.zip"
        )
        print("------------------------------------------------------------")
        print("  [1] Respaldar TODAS las partidas nuevas o modificadas [Enter]")
        print("  [2] Elegir partidas por usuario")
        print("  [3] Elegir juegos específicos (ordenados por más recientes)")
        print("  [4] Filtros avanzados (solo PS5/PS4, tamaño, forzar copia)")
        print("  [5] Volver al Hub Principal")
        print("------------------------------------------------------------")

        choice = input("Elige una opción [1-5] (Enter=1): ").strip() or "1"
        if choice in ("5", "b", "q", "volver"):
            return

        selected: list[SaveEntry] = []
        force_now = False

        if choice == "1":
            selected = list(save_catalog.entries)

        elif choice == "2":
            user_list = sorted(
                save_catalog.users.values(), key=lambda u: u.name.lower()
            )
            print("\nUsuarios en la consola:")
            for idx, u in enumerate(user_list, 1):
                u_entries = [
                    e for e in save_catalog.entries if e.user_id_hex == u.user_id_hex
                ]
                u_stats = count_local_saves_status(u_entries, backup_root)
                print(
                    f"  [{idx}] {u.name} [{u.user_id_hex}] — {u_stats['total']} partidas "
                    f"({format_size(u_stats['total_bytes'])} | pendientes: {u_stats['pending_count']})"
                )
            raw_u = input("\nElige usuario(s) (ej: 1 o 1,2 | Enter=cancelar): ").strip()
            if not raw_u:
                continue
            try:
                idxs = parse_index_selection(raw_u, len(user_list))
                user_ids = (
                    [user_list[i].user_id_hex for i in idxs]
                    if idxs is not None
                    else [t.strip() for t in raw_u.split(",")]
                )
            except ValueError as exc:
                print(f"  Entrada inválida: {exc}")
                continue
            selected = save_catalog.filter(SaveFilter(users=user_ids))

        elif choice == "3":
            shown = print_saves_table(save_catalog.entries, backup_root, limit=40)
            if not shown:
                continue
            raw_g = input(
                "Elige números (ej: 1,2,5) o escribe nombre/TitleID (Enter=cancelar): "
            ).strip()
            if not raw_g:
                continue
            try:
                idxs = parse_index_selection(raw_g, len(shown))
                if idxs is not None:
                    selected = [shown[i] for i in idxs]
                else:
                    needles = [t.strip() for t in raw_g.split(",") if t.strip()]
                    selected = save_catalog.filter(SaveFilter(games=needles))
            except ValueError as exc:
                print(f"  Entrada inválida: {exc}")
                continue

        elif choice == "4":
            plat_raw = input(
                "Plataforma [1=Ambas, 2=Solo PS5, 3=Solo PS4] (Enter=1): "
            ).strip()
            platform = {"2": "PS5", "3": "PS4"}.get(plat_raw, "all")
            games_raw = input(
                "Juego(s) o TitleID separados por coma (Enter=todos): "
            ).strip()
            users_raw = input("Usuario(s) separados por coma (Enter=todos): ").strip()
            try:
                min_s = parse_size_bytes(
                    input("Tamaño mínimo ej. 10M (Enter=sin límite): ")
                )
                max_s = parse_size_bytes(
                    input("Tamaño máximo ej. 500M (Enter=sin límite): ")
                )
            except ValueError as exc:
                print(f"  Error: {exc}")
                continue
            force_ans = (
                input("¿Forzar copia aunque ya estén al día? [s/N]: ").strip().lower()
            )
            force_now = force_ans in ("s", "si", "sí", "y", "yes")
            selected = save_catalog.filter(
                SaveFilter(
                    games=[g.strip() for g in games_raw.split(",") if g.strip()]
                    or None,
                    users=[u.strip() for u in users_raw.split(",") if u.strip()]
                    or None,
                    platform=platform,
                    min_size=min_s,
                    max_size=max_s,
                )
            )
        else:
            print("  Opción no válida.")
            continue

        if not selected:
            print("\n  Ninguna partida coincide con la selección.")
            continue

        sel_stats = count_local_saves_status(selected, backup_root)
        to_dl_count = sel_stats["total"] if force_now else sel_stats["pending_count"]
        to_dl_bytes = (
            sel_stats["total_bytes"] if force_now else sel_stats["pending_bytes"]
        )
        print(
            f"\n  Selección: {sel_stats['total']} partidas ({format_size(sel_stats['total_bytes'])}) | "
            f"Al día: {sel_stats['synced']} | Por transferir: {to_dl_count} ({format_size(to_dl_bytes)})"
        )

        if to_dl_count == 0 and not force_now:
            ans = (
                input(
                    "  Todas las partidas seleccionadas ya están al día. ¿Forzar copia? [s/N]: "
                )
                .strip()
                .lower()
            )
            if ans not in ("s", "si", "sí", "y", "yes"):
                continue
            force_now = True
        else:
            confirm = input("  ¿Iniciar respaldo ahora? [S/n]: ").strip().lower()
            if confirm in ("n", "no"):
                continue

        print("")
        report = backup_saves_on_session(
            session,
            selected,
            backup_root,
            console_id=console_id,
            force=force_now,
            keep_history=keep_history,
            on_log=bar.log,
            on_progress=bar.update_save,
        )
        bar.clear_line()
        print_save_backup_summary(report, backup_root)


# ---------------------------------------------------------------------------
# Hub Principal Unificado (sobre una sola sesión abierta de Data Transfer)
# ---------------------------------------------------------------------------


def run_unified_hub(
    session: ReadOnlyMediaSession,
    console_name: str,
    console_id: str,
    save_catalog: SaveCatalog,
    storage_audit: StorageAudit,
    media_root: Path,
    backup_root: Path,
    keep_history: int,
    bar: TerminalProgressBar,
    overwrite_default: bool = False,
) -> None:
    assert session.catalog is not None

    while True:
        all_media = session.catalog.filter(MediaFilter(include_sdr=False))
        m_tot, m_exist, m_pend_b, _ = count_local_status(all_media, media_root)
        s_stats = count_local_saves_status(save_catalog.entries, backup_root)

        print("\n============================================================")
        print(f"  HUB PS5 DIRECTLAN — {console_name} (100 % Solo Lectura)")
        print("============================================================")
        print(
            f"  Galería Media : {m_tot} archivos | En PC: {m_exist} | "
            f"Nuevos: {m_tot - m_exist} ({format_size(m_pend_b)})"
        )
        print(
            f"  Partidas Save : {s_stats['total']} partidas | Al día: {s_stats['synced']} | "
            f"Pendientes: {s_stats['pending_count']} ({format_size(s_stats['pending_bytes'])})"
        )
        print(f"  Almacenado PS5: {format_size(storage_audit.total_bytes)} indexados")
        print("------------------------------------------------------------")
        print("  [1] Galería Multimedia (Fotos 4K/HDR, Videos y Favoritos)")
        print("  [2] Copias de Seguridad de Partidas (PS5 y PS4)")
        print("  [3] Respaldar Perfiles, Avatares y Registro de Consola (~9 MiB)")
        print("  [4] Auditoría de Almacenamiento de la PS5")
        print("  [5] Salir y cerrar sesión limpiamente (reinicia la PS5)")
        print("------------------------------------------------------------")

        choice = input("Elige una opción [1-5]: ").strip()

        if choice == "1":
            run_media_submenu(
                session, media_root, bar, overwrite_default=overwrite_default
            )
        elif choice == "2":
            run_saves_submenu(
                session, save_catalog, backup_root, console_id, keep_history, bar
            )
        elif choice == "3":
            print("\n  Respaldando perfiles, avatares, diccionarios y registro 0xB5...")
            prof_report = backup_profiles_on_session(
                session,
                backup_root,
                console_id=console_id,
                on_log=bar.log,
            )
            print_profile_backup_summary(prof_report)
        elif choice == "4":
            print_storage_audit(storage_audit, f"en vivo: {console_name}")
            input("Pulsa Enter para volver al Hub...")
        elif choice in ("5", "q", "quit", "salir"):
            return
        else:
            print("  Opción no válida.")


# ---------------------------------------------------------------------------
# Asistente principal (`python -m ps5_media_extractor`)
# ---------------------------------------------------------------------------


def _find_latest_cached_db(data_dir: Path) -> Optional[Path]:
    cache_dbs = sorted(
        (Path(data_dir).expanduser().resolve() / "cache").glob(
            "*/Transfer-Metadata/metadata.db"
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if cache_dbs:
        return cache_dbs[0]
    legacy = Path("probe_output") / "Transfer-Metadata" / "metadata.db"
    return legacy if legacy.is_file() else None


def cmd_wizard(args: argparse.Namespace) -> int:
    data_dir = args.data_dir
    garlic_dir = args.garlic_dir

    print("============================================================")
    print("  PS5 DirectLAN — Galería 4K/HDR, Partidas y Perfiles por LAN")
    print("  Sin USB ni Jailbreak | 100 % Solo Lectura | GPL-3.0")
    print("============================================================")

    settings = load_app_settings(data_dir)
    if args.config:
        oracle_cfg = load_oracle_config(
            args.config,
            local_host=args.oracle_host,
            local_port=args.oracle_port,
            force_local=args.local_oracle,
        )
    else:
        if not settings.configured or (
            settings.use_remote_oracle and not settings.worker_key
        ):
            settings = run_setup_wizard(data_dir, settings)
        oracle_cfg = settings.to_oracle_config()

    media_root = args.out or Path(settings.output_dir or DEFAULT_OUT_DIR)
    backup_root = args.backup_out or Path(settings.backup_dir or DEFAULT_BACKUP_DIR)

    while True:
        console = select_ps5_console(data_dir, garlic_dir)
        if console is None:
            print("Hasta pronto.")
            return 0
        if console.get("_action") == "setup":
            settings = run_setup_wizard(data_dir, settings)
            oracle_cfg = settings.to_oracle_config()
            media_root = args.out or Path(settings.output_dir or DEFAULT_OUT_DIR)
            backup_root = args.backup_out or Path(
                settings.backup_dir or DEFAULT_BACKUP_DIR
            )
            continue
        if console.get("_action") == "audit":
            db = _find_latest_cached_db(data_dir)
            if db is None:
                print(
                    "\n  Aún no hay ningún metadata.db en caché. Conecta una vez a tu PS5 primero."
                )
            else:
                print_storage_audit(
                    build_storage_audit(db, garlic_dir), f"offline: {db.name}"
                )
            continue
        break

    prefix_path, prior_meta = ensure_console_identity(
        console, oracle_cfg, data_dir, garlic_dir
    )
    work_dir = console_work_dir(data_dir, console["hostId"])

    conn = ConnectionOptions(
        ps5_ip=console["host"],
        oracle_config=oracle_cfg,
        prefix_path=prefix_path,
        prior_metadata=prior_meta,
        prefer_ipv6=settings.prefer_ipv6,
        garlic_dir=garlic_dir,
    )

    bar = TerminalProgressBar()
    print(f"\n[Paso 3/3] Conectando con {console['name']} ({console['host']})...")
    try:
        with ReadOnlyMediaSession(
            conn,
            work_dir,
            on_log=bar.log,
            on_power_prompt=lambda: bar.log(
                ">>> ACCIÓN REQUERIDA: Pulsa brevemente el botón de encendido de la PS5 hasta oír 1 pitido y suéltalo. <<<"
            ),
        ) as session:
            assert session.metadata_db_path is not None
            save_catalog = load_save_catalog(session.metadata_db_path, garlic_dir)
            storage_audit = build_storage_audit(session.metadata_db_path, garlic_dir)
            cid = session.host_id or str(console.get("hostId") or "").upper()
            run_unified_hub(
                session,
                console["name"],
                cid,
                save_catalog,
                storage_audit,
                media_root,
                backup_root,
                settings.keep_history,
                bar,
                overwrite_default=args.overwrite,
            )
        print("\n[OK] Sesión cerrada limpiamente (DisconnectPS5 enviado).")
        return 0
    except KeyboardInterrupt:
        bar.clear_line()
        print("\n[ps5-suite] Interrumpido por el usuario. Sesión cerrada limpiamente.")
        return 130


# ---------------------------------------------------------------------------
# Subcomandos directos (setup, audit, list, pair, download, saves)
# ---------------------------------------------------------------------------


def _resolve_cli_connection(
    args: argparse.Namespace,
) -> tuple[ConnectionOptions, AppSettings]:
    settings = load_app_settings(args.data_dir)
    if (
        args.config
        or getattr(args, "worker_key", None)
        or getattr(args, "local_oracle", False)
    ):
        oracle_cfg = load_oracle_config(
            args.config,
            worker_key=getattr(args, "worker_key", None)
            or os.environ.get("GARLIC_WORKER_KEY"),
            server_url=getattr(args, "server_url", None),
            proxy_url=getattr(args, "proxy_url", None),
            local_host=getattr(args, "oracle_host", None),
            local_port=getattr(args, "oracle_port", None),
            force_local=getattr(args, "local_oracle", False),
        )
    elif settings.configured:
        oracle_cfg = settings.to_oracle_config()
    else:
        raise RuntimeError(
            "No hay configuración guardada. Ejecuta primero `python -m ps5_media_extractor` "
            "para completar la configuración inicial o pasa `--config <ruta>`."
        )

    prefix_path = getattr(args, "prefix_file", None)
    prior_meta = getattr(args, "prior_metadata", None)
    account_id = getattr(args, "account_id", None)

    if not any((account_id, prefix_path, prior_meta)):
        pairings_dir = Path(args.data_dir).expanduser().resolve() / "pairings"
        if pairings_dir.is_dir():
            prefixes = sorted(pairings_dir.glob("*.prefix"))
            if len(prefixes) == 1:
                prefix_path = prefixes[0]
        if prefix_path is None:
            cached = _find_latest_cached_db(args.data_dir)
            if cached is not None:
                prior_meta = cached

    conn = ConnectionOptions(
        ps5_ip=getattr(args, "host", None),
        oracle_config=oracle_cfg,
        account_id=account_id,
        prefix_path=prefix_path,
        prior_metadata=prior_meta,
        prefer_ipv6=getattr(args, "prefer_ipv6", "auto"),
        interface=getattr(args, "interface", "") or "",
        hardware=getattr(args, "hardware", 0),
        skip_launch=getattr(args, "skip_launch", False),
        skip_power=getattr(args, "skip_power", False),
        max_retries=getattr(args, "retries", 2),
        garlic_dir=args.garlic_dir,
    )
    return conn, settings


def cmd_setup(args: argparse.Namespace) -> int:
    run_setup_wizard(args.data_dir)
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    db_path = args.db or _find_latest_cached_db(args.data_dir)
    if db_path is None:
        raise FileNotFoundError(
            "No hay ningún metadata.db en caché; pásalo con --db o conecta una vez a la PS5."
        )
    audit = build_storage_audit(db_path, args.garlic_dir)
    print_storage_audit(audit, f"offline: {db_path.name}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    settings = load_app_settings(args.data_dir)
    output_root = args.out or Path(settings.output_dir or DEFAULT_OUT_DIR)
    db_path = args.db or _find_latest_cached_db(args.data_dir)
    if db_path is None:
        raise FileNotFoundError("No hay ningún metadata.db en caché; pásalo con --db.")

    catalog = load_media_catalog(db_path, args.garlic_dir)
    flt = MediaFilter(
        media_type=args.type,
        include_sdr=args.include_sdr,
        favorites_only=args.favorites,
        games=args.game,
        date_from=parse_iso_date(args.date_from),
        date_to=parse_iso_date(args.date_to),
        min_size=parse_size_bytes(args.min_size),
        max_size=parse_size_bytes(args.max_size),
    )
    selected = catalog.filter(flt)
    print(f"Catálogo offline: {db_path.resolve()}")
    print_games_table(catalog, selected, output_root)
    return 0


def cmd_pair(args: argparse.Namespace) -> int:
    attach_garlic_repo(args.garlic_dir)
    conn, _ = _resolve_cli_connection(args)
    assert conn.oracle_config is not None
    console = select_ps5_console(args.data_dir, args.garlic_dir)
    if console is None or console.get("_action"):
        return 0
    p_path = args.prefix_file or pairing_prefix_path(args.data_dir, console["hostId"])
    if p_path.is_file():
        p_path.unlink()
    ensure_console_identity(console, conn.oracle_config, args.data_dir, args.garlic_dir)
    return 0


def cmd_download(args: argparse.Namespace) -> int:
    conn, settings = _resolve_cli_connection(args)
    output_root = args.out or Path(settings.output_dir or DEFAULT_OUT_DIR)
    flt = MediaFilter(
        media_type=args.type,
        include_sdr=args.include_sdr,
        favorites_only=args.favorites,
        games=args.game,
        date_from=parse_iso_date(args.date_from),
        date_to=parse_iso_date(args.date_to),
        min_size=parse_size_bytes(args.min_size),
        max_size=parse_size_bytes(args.max_size),
    )
    work_dir = args.work_dir or (
        Path(args.data_dir).expanduser().resolve() / "cache" / "LAST"
    )
    bar = TerminalProgressBar()

    try:
        _, _, report = download_media_with_retries(
            conn,
            flt,
            output_root,
            work_dir,
            overwrite=args.overwrite,
            on_log=bar.log,
            on_power_prompt=lambda: bar.log(
                ">>> ACCIÓN REQUERIDA: Pulsa brevemente el botón de encendido de la PS5 hasta oír 1 pitido y suéltalo. <<<"
            ),
            on_progress=bar.update,
        )
        bar.clear_line()
        print_transfer_summary(report, output_root)
        return 0
    except KeyboardInterrupt:
        bar.clear_line()
        print("\n[ps5-suite] Cancelado por el usuario. Sesión cerrada limpiamente.")
        return 130


def cmd_saves(args: argparse.Namespace) -> int:
    conn, settings = _resolve_cli_connection(args)
    backup_root = args.backup_out or Path(settings.backup_dir or DEFAULT_BACKUP_DIR)
    keep_history = (
        args.keep_history if args.keep_history is not None else settings.keep_history
    )
    flt = SaveFilter(
        games=args.game,
        users=args.user,
        platform=args.platform,
        min_size=parse_size_bytes(args.min_size),
        max_size=parse_size_bytes(args.max_size),
    )
    work_dir = args.work_dir or (
        Path(args.data_dir).expanduser().resolve() / "cache" / "LAST"
    )
    bar = TerminalProgressBar()

    try:
        with ReadOnlyMediaSession(
            conn,
            work_dir,
            on_log=bar.log,
            on_power_prompt=lambda: bar.log(
                ">>> ACCIÓN REQUERIDA: Pulsa brevemente el botón de encendido de la PS5 hasta oír 1 pitido y suéltalo. <<<"
            ),
        ) as session:
            assert session.metadata_db_path is not None
            save_catalog = load_save_catalog(session.metadata_db_path, args.garlic_dir)
            selected = save_catalog.filter(flt)
            report = backup_saves_on_session(
                session,
                selected,
                backup_root,
                console_id=session.host_id,
                force=args.force,
                keep_history=keep_history,
                on_log=bar.log,
                on_progress=bar.update_save,
            )
            if args.with_profiles:
                prof_report = backup_profiles_on_session(
                    session, backup_root, console_id=session.host_id, on_log=bar.log
                )
                print_profile_backup_summary(prof_report)
        bar.clear_line()
        print_save_backup_summary(report, backup_root)
        return 0
    except KeyboardInterrupt:
        bar.clear_line()
        print("\n[ps5-suite] Cancelado por el usuario. Sesión cerrada limpiamente.")
        return 130


def cmd_restore(args: argparse.Namespace) -> int:
    from .save_restore import run_restore_cli

    settings = load_app_settings(args.data_dir)
    backup_root = args.backup_out or Path(settings.backup_dir or DEFAULT_BACKUP_DIR)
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


def cmd_gui(args: argparse.Namespace) -> int:
    from .web_ui import launch_web_ui

    return launch_web_ui(
        data_dir=args.data_dir,
        garlic_dir=args.garlic_dir,
        port=args.port,
        open_browser=not args.no_browser,
        auto_exit=not args.no_auto_exit,
    )


# ---------------------------------------------------------------------------
# Parser CLI (sin subcomando = Hub Unificado automático)
# ---------------------------------------------------------------------------


def _add_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="Carpeta de ajustes y caché local",
    )
    p.add_argument("--garlic-dir", type=Path, help="Ruta al repositorio GarlicTransfer")
    p.add_argument("--out", type=Path, help="Carpeta de salida para Galería Multimedia")
    p.add_argument(
        "--backup-out",
        type=Path,
        help="Carpeta de salida para Copias de Seguridad (Partidas/Perfiles)",
    )


def _add_connection_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--config",
        type=Path,
        help="config.json (SaveGarage) o config.ini (GarlicTransfer)",
    )
    p.add_argument(
        "--worker-key", help="Worker key de GarlicSaves (o env GARLIC_WORKER_KEY)"
    )
    p.add_argument("--server-url", help="URL de GarlicSaves")
    p.add_argument("--proxy-url", help="Proxy HTTP/HTTPS opcional")
    p.add_argument(
        "--local-oracle", action="store_true", help="Usar oráculo local en LAN"
    )
    p.add_argument("--oracle-host", help="IP del oráculo local")
    p.add_argument(
        "--oracle-port", type=int, help="Puerto del oráculo local (defecto: 9022)"
    )
    p.add_argument("--host", help="IP de la PS5")
    p.add_argument("--account-id", help="PSN Account ID decimal")
    p.add_argument("--prefix-file", type=Path, help="Archivo .prefix de 32 bytes")
    p.add_argument("--prior-metadata", type=Path, help="metadata.db previo")
    p.add_argument("--prefer-ipv6", choices=("auto", "true", "false"), default="auto")
    p.add_argument("--interface", help="Interfaz de red para IPv6 link-local")
    p.add_argument(
        "--hardware", type=int, default=0, help="Hardware ID manual (0=auto)"
    )
    p.add_argument("--skip-launch", action="store_true", help="Omitir LAUNCH4")
    p.add_argument("--skip-power", action="store_true", help="Omitir 0x91")
    p.add_argument(
        "--retries", type=int, default=2, help="Reintentos ante cortes de red"
    )
    p.add_argument("--work-dir", type=Path, help="Carpeta temporal para metadata.db")


def _add_media_filter_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--type", choices=("all", "photos", "videos"), default="all")
    p.add_argument(
        "--include-sdr",
        action="store_true",
        help="Incluir copias SDR (.jpg) de fotos HDR",
    )
    p.add_argument(
        "--favorites",
        action="store_true",
        help="Solo elementos marcados como Favoritos en la PS5",
    )
    p.add_argument(
        "--game",
        action="append",
        help="Filtrar por TitleID o parte del nombre (repetible)",
    )
    p.add_argument("--date-from", help="Fecha inicio YYYY-MM-DD")
    p.add_argument("--date-to", help="Fecha fin YYYY-MM-DD")
    p.add_argument("--min-size", help="Tamaño mínimo (ej: 500K, 10M)")
    p.add_argument("--max-size", help="Tamaño máximo (ej: 200M, 2G)")


def build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="python -m ps5_media_extractor",
        description="PS5 DirectLAN sin USB ni Jailbreak (Galería 4K/HDR, Partidas, Perfiles y Auditoría — 100 % solo lectura).",
    )
    _add_common_args(root)
    root.add_argument(
        "--config", type=Path, help="Archivo de configuración externo opcional"
    )
    root.add_argument(
        "--local-oracle", action="store_true", help="Usar oráculo local en LAN"
    )
    root.add_argument("--oracle-host", help="IP del oráculo local")
    root.add_argument("--oracle-port", type=int, help="Puerto del oráculo local")
    root.add_argument(
        "--overwrite",
        action="store_true",
        help="Sobrescribir archivos multimedia existentes",
    )
    root.set_defaults(func=cmd_wizard)

    sub = root.add_subparsers(dest="command", required=False)

    p_setup = sub.add_parser(
        "setup", help="Configurar o actualizar credenciales y carpetas"
    )
    _add_common_args(p_setup)
    p_setup.set_defaults(func=cmd_setup)

    p_audit = sub.add_parser(
        "audit",
        help="Mostrar auditoría offline de almacenamiento desde el último metadata.db",
    )
    _add_common_args(p_audit)
    p_audit.add_argument("--db", type=Path, help="Ruta manual a un metadata.db")
    p_audit.set_defaults(func=cmd_audit)

    p_ls = sub.add_parser(
        "list", help="Consultar offline la Galería Multimedia y su estado en PC"
    )
    _add_common_args(p_ls)
    p_ls.add_argument("--db", type=Path, help="Ruta manual a un metadata.db")
    _add_media_filter_args(p_ls)
    p_ls.set_defaults(func=cmd_list)

    p_pair = sub.add_parser(
        "pair", help="Emparejar (o re-emparejar) una PS5 desde el menú Data Transfer"
    )
    _add_common_args(p_pair)
    _add_connection_args(p_pair)
    p_pair.set_defaults(func=cmd_pair)

    p_dl = sub.add_parser(
        "download", help="Descarga directa de Galería Multimedia por CLI"
    )
    _add_common_args(p_dl)
    _add_connection_args(p_dl)
    _add_media_filter_args(p_dl)
    p_dl.add_argument(
        "--overwrite", action="store_true", help="Sobrescribir archivos existentes"
    )
    p_dl.set_defaults(func=cmd_download)

    p_sv = sub.add_parser(
        "saves", help="Respaldo incremental directo de partidas (PS5/PS4) por CLI"
    )
    _add_common_args(p_sv)
    _add_connection_args(p_sv)
    p_sv.add_argument(
        "--game", action="append", help="Filtrar por TitleID o nombre (repetible)"
    )
    p_sv.add_argument(
        "--user", action="append", help="Filtrar por usuario o user_id hex (repetible)"
    )
    p_sv.add_argument("--platform", choices=("all", "PS5", "PS4"), default="all")
    p_sv.add_argument("--min-size", help="Tamaño mínimo (ej: 10M)")
    p_sv.add_argument("--max-size", help="Tamaño máximo (ej: 500M)")
    p_sv.add_argument(
        "--keep-history",
        type=int,
        help="Versiones previas en _Historial/ (defecto: settings.json)",
    )
    p_sv.add_argument(
        "--force", action="store_true", help="Respaldar aunque ya estén al día"
    )
    p_sv.add_argument(
        "--with-profiles",
        action="store_true",
        help="Incluir respaldo de perfiles y registro 0xB5",
    )
    p_sv.set_defaults(func=cmd_saves)
    p_res = sub.add_parser(
        "restore",
        help="Módulo aislado: verificar o restaurar partidas respaldadas hacia la PS5",
    )
    _add_common_args(p_res)
    p_res.add_argument("--config", type=Path, help="config.json / config.ini opcional")
    p_res.add_argument(
        "--history",
        action="store_true",
        help="Incluir versiones anteriores en _Historial/*.zip",
    )
    p_res.add_argument(
        "--verify",
        action="store_true",
        help="Solo verificar integridad SHA-256 offline",
    )
    p_res.add_argument(
        "--dry-run",
        action="store_true",
        help="Simular y generar staging offline sin abrir puertos",
    )
    p_res.add_argument(
        "--name", default="PS5DirectLAN", help="Nombre visible del PC en la PS5"
    )
    p_res.add_argument(
        "--system-version", default="14200007", help="Versión DDP anunciada"
    )
    p_res.set_defaults(func=cmd_restore)

    # -----------------------------------------------------------------------
    # Interfaz gráfica web local
    # -----------------------------------------------------------------------

    p_gui = sub.add_parser(
        "gui", help="Abrir la Interfaz Gráfica Web Local en tu navegador"
    )
    _add_common_args(p_gui)
    p_gui.add_argument(
        "--port", type=int, default=0, help="Puerto local (0=automático)"
    )
    p_gui.add_argument(
        "--no-browser",
        action="store_true",
        help="No abrir el navegador automáticamente",
    )
    p_gui.add_argument(
        "--no-auto-exit",
        action="store_true",
        help="Mantener el servidor activo al cerrar la pestaña",
    )
    p_gui.set_defaults(func=cmd_gui)

    return root


def main(argv: Optional[list[str]] = None) -> int:
    configure_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:  # noqa: BLE001
        print(f"\n[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
