#!/usr/bin/env python3
"""
Fase C: Lanzador de Escritorio Nativo para PS5 DirectLAN (Windows 10/11).

- Intercepta '--internal-dt-source' para ejecutar poc.dt_source dentro del .exe compilado.
- Fija el directorio de trabajo junto al .exe en modo portable.
- Arranca la interfaz en ventana nativa (pywebview si está instalado, Microsoft Edge --app=
  como motor nativo sin dependencias, o navegador predeterminado como respaldo).
- Garantiza cierre limpio con DisconnectPS5 (0x94) al cerrar la ventana.

GPL-3.0-or-later
"""

from __future__ import annotations

import atexit
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Optional
from . import is_compiled_app
from .app_config import DEFAULT_DATA_DIR
from .media_transfer import attach_garlic_repo
from .web_ui import SuiteController, _LifecycleState, _LocalHTTPServer, make_handler


def _configure_portable_environment() -> Path:
    """En modo compilado (.exe), fija CWD junto al ejecutable y redirige logs si no hay consola."""
    if is_compiled_app():
        app_root = Path(sys.executable).resolve().parent
        os.chdir(app_root)
    else:
        app_root = Path.cwd().resolve()

    data_dir = (app_root / DEFAULT_DATA_DIR).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    # En ejecutable --noconsole, sys.stdout/sys.stderr son None; redirigir a app.log evita fallos en print()
    if sys.stdout is None or sys.stderr is None:
        log_path = data_dir / "app.log"
        log_stream = log_path.open("a", encoding="utf-8", errors="replace", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_stream
        if sys.stderr is None:
            sys.stderr = log_stream
        if getattr(sys, "__stdout__", None) is None:
            sys.__stdout__ = log_stream
        if getattr(sys, "__stderr__", None) is None:
            sys.__stderr__ = log_stream

    return data_dir


def _run_internal_dt_source() -> int:
    """Ejecuta poc.dt_source cuando el .exe se invoca a sí mismo desde save_restore.py."""
    if getattr(sys, "__stdout__", None) is None:
        devnull = open(os.devnull, "w", encoding="utf-8")
        sys.stdout = devnull
        sys.__stdout__ = devnull
    if getattr(sys, "__stderr__", None) is None:
        devnull_err = open(os.devnull, "w", encoding="utf-8")
        sys.stderr = devnull_err
        sys.__stderr__ = devnull_err

    sys.argv = [sys.argv[0]] + [
        arg for arg in sys.argv[1:] if arg != "--internal-dt-source"
    ]
    attach_garlic_repo(None)
    from poc import dt_source

    dt_source.main()
    return 0


def _find_edge_or_chrome() -> Optional[str]:
    """Localiza Microsoft Edge (preinstalado en Windows 10/11) o Chrome para modo --app=."""
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        / "Microsoft"
        / "Edge"
        / "Application"
        / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "Microsoft"
        / "Edge"
        / "Application"
        / "msedge.exe",
        Path(os.environ.get("LocalAppData", ""))
        / "Microsoft"
        / "Edge"
        / "Application"
        / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "Google"
        / "Chrome"
        / "Application"
        / "chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        / "Google"
        / "Chrome"
        / "Application"
        / "chrome.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return shutil.which("msedge") or shutil.which("chrome")


def _try_launch_pywebview(url: str) -> bool:
    try:
        import webview  # type: ignore[import-not-found]
    except Exception:
        return False

    webview.create_window(
        "PS5 DirectLAN — Galería 4K/HDR, Partidas y Respaldo",
        url,
        width=1280,
        height=860,
        min_size=(960, 640),
        background_color="#0b0f19",
    )
    webview.start()
    return True


def _launch_edge_app_window(url: str, data_dir: Path) -> Optional[subprocess.Popen]:
    browser = _find_edge_or_chrome()
    if not browser:
        return None
    profile_dir = (data_dir / "webview_profile").resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        browser,
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        "--window-size=1280,860",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
    ]
    try:
        return subprocess.Popen(cmd)
    except OSError:
        return None


def main() -> int:
    if "--internal-dt-source" in sys.argv:
        return _run_internal_dt_source()

    data_dir = _configure_portable_environment()
    controller = SuiteController(data_dir=data_dir)
    token = secrets.token_urlsafe(24)
    server_box: list[Optional[_LocalHTTPServer]] = [None]

    def _stop_server() -> None:
        srv = server_box[0]
        if srv is not None:
            srv.shutdown()

    lifecycle = _LifecycleState(_stop_server)
    server = _LocalHTTPServer(
        ("127.0.0.1", 0), make_handler(controller, token, lifecycle)
    )
    server_box[0] = server
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"

    atexit.register(controller.shutdown)

    def _watchdog() -> None:
        while not lifecycle.stopping:
            time.sleep(0.4)
            if lifecycle.should_auto_exit(3.0):
                st = controller.get_state()
                if st["task"]["busy"] or st["restore_active"]:
                    continue
                lifecycle.trigger_shutdown()
                return

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    threading.Thread(target=_watchdog, daemon=True).start()

    try:
        # 1) Ventana nativa pywebview (si está instalado)
        if _try_launch_pywebview(url):
            lifecycle.trigger_shutdown()
            server_thread.join(timeout=5.0)
            return 0

        # 2) Ventana de aplicación nativa con Edge/Chrome (--app=)
        started_at = time.monotonic()
        proc = _launch_edge_app_window(url, data_dir)
        if proc is not None:
            while proc.poll() is None and not lifecycle.stopping:
                time.sleep(0.3)
            # Si el usuario cerró la ventana --app tras estar abierta > 1.5s, cerrar limpio de inmediato
            if not lifecycle.stopping and (time.monotonic() - started_at) > 1.5:
                st = controller.get_state()
                if not st["task"]["busy"] and not st["restore_active"]:
                    lifecycle.trigger_shutdown()
            server_thread.join()
            return 0

        # 3) Respaldo: navegador predeterminado con cierre automático al cerrar pestaña
        webbrowser.open(url)
        server_thread.join()
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        lifecycle.stopping = True
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        controller.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
