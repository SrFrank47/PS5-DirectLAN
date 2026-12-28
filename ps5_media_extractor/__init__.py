"""PS5 DirectLAN — Transferencia de galería 4K/HDR, backups y restauración LAN sin Jailbreak."""

from __future__ import annotations

import sys
from pathlib import Path

__app_name__ = "PS5 DirectLAN"
__version__ = "1.0.0"


def is_compiled_app() -> bool:
    """Devuelve True tanto en compilaciones PyInstaller como Nuitka."""
    return bool(getattr(sys, "frozen", False) or "__compiled__" in globals())


def app_bundle_dir() -> Path:
    """Carpeta donde residen los recursos empaquetados (web/, GarlicTransfer/poc/)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    if is_compiled_app():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent
