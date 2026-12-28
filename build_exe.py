#!/usr/bin/env python3
"""
Empaquetador portable para PS5 DirectLAN.

Modos disponibles:
  - embeddable (predeterminado): usa Python Embeddable oficial firmado por PSF (0/69 AV).
  - nuitka / pyinstaller       : compilación opcional a .exe monolítico.

Uso:
    python build_exe.py
    python build_exe.py --backend embeddable --py-version 3.13.2

Salida:
    dist/PS5_DirectLAN/PS5_DirectLAN.bat   (en modo embeddable)
    dist/PS5_DirectLAN/PS5_DirectLAN.exe   (en modo nuitka / pyinstaller)

GPL-3.0-or-later
"""

from __future__ import annotations

import argparse
import os
import shutil
import struct
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP_NAME = "PS5_DirectLAN"
DEFAULT_EMBED_PY_VERSION = "3.13.2"
VERSION_FILE = ROOT / "build" / "version_info.txt"
ENTRY_STUB = ROOT / "build" / "_entry_desktop.py"
ICON_PATH = ROOT / "assets" / "icon.ico"
CACHE_DIR = ROOT / "build" / "cache"


def generate_default_icon(dest: Path) -> Path:
    """Genera un icono .ico clásico (64x64 BGRA BMP-DIB 32-bit) sin Pillow."""
    dest.parent.mkdir(parents=True, exist_ok=True)

    w, h = 64, 64
    cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
    xor_data = bytearray()
    and_data = bytearray()
    and_row_bytes = ((w + 31) // 32) * 4

    for y in range(h - 1, -1, -1):
        and_row = bytearray(and_row_bytes)
        for x in range(w):
            dx = max(0.0, abs(x - cx) - (cx - 14.0))
            dy = max(0.0, abs(y - cy) - (cy - 14.0))
            corner_dist = (dx * dx + dy * dy) ** 0.5
            if corner_dist > 14.0:
                xor_data.extend((0, 0, 0, 0))
                and_row[x // 8] |= 0x80 >> (x % 8)
                continue

            t = y / (h - 1)
            r = int(14 + 10 * t)
            g = int(22 + 16 * t)
            b = int(42 + 28 * t)

            dist = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
            if 15.0 <= dist <= 21.0:
                tx = x / (w - 1)
                r = int(47 * (1 - tx) + 0 * tx)
                g = int(129 * (1 - tx) + 180 * tx)
                b = int(247 * (1 - tx) + 216 * tx)
            elif dist <= 7.0:
                r, g, b = 230, 237, 247
            elif corner_dist > 12.2:
                r, g, b = 47, 129, 247

            xor_data.extend((b, g, r, 255))
        and_data.extend(and_row)

    dib_hdr = struct.pack(
        "<IiiHHIIiiII",
        40,
        w,
        h * 2,
        1,
        32,
        0,
        len(xor_data) + len(and_data),
        0,
        0,
        0,
        0,
    )
    payload = dib_hdr + bytes(xor_data) + bytes(and_data)
    ico_hdr = struct.pack("<HHH", 0, 1, 1)
    ico_entry = struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(payload), 22)
    dest.write_bytes(ico_hdr + ico_entry + payload)
    return dest


def generate_version_file(dest: Path) -> Path:
    """Genera el archivo de metadatos PE de Windows (solo para PyInstaller)."""
    from ps5_media_extractor import __version__

    parts = [int(p) for p in __version__.split(".") if p.isdigit()]
    while len(parts) < 4:
        parts.append(0)
    v_tuple = tuple(parts[:4])
    v_str = ".".join(str(x) for x in v_tuple)

    content = f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={v_tuple},
    prodvers={v_tuple},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo(
      [
        StringTable(
          '040904B0',
          [
            StringStruct('CompanyName', 'PS5 DirectLAN'),
            StringStruct('FileDescription', 'PS5 DirectLAN - Transferencia LAN sin Jailbreak'),
            StringStruct('FileVersion', '{v_str}'),
            StringStruct('InternalName', '{APP_NAME}'),
            StringStruct('LegalCopyright', 'GPL-3.0-or-later'),
            StringStruct('OriginalFilename', '{APP_NAME}.exe'),
            StringStruct('ProductName', 'PS5 DirectLAN'),
            StringStruct('ProductVersion', '{v_str}')
          ]
        )
      ]
    ),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")
    return dest


def _download_embeddable_python(py_version: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    zip_name = f"python-{py_version}-embed-amd64.zip"
    cached = CACHE_DIR / zip_name
    if cached.is_file() and cached.stat().st_size > 1_000_000:
        print(f"  [cache] Usando {cached.name}")
        return cached

    url = f"https://www.python.org/ftp/python/{py_version}/{zip_name}"
    print(f"  [descarga] {url}")
    tmp = cached.with_suffix(".zip.part")
    try:
        with urllib.request.urlopen(url, timeout=60) as resp, tmp.open("wb") as out:
            shutil.copyfileobj(resp, out, length=1024 * 1024)
        os.replace(tmp, cached)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return cached


def _build_with_embeddable(
    poc_dir: Path,
    garlic_dir: Path,
    icon_file: Path,
    py_version: str = DEFAULT_EMBED_PY_VERSION,
) -> int:
    print("============================================================")
    print(f"  Empaquetando {APP_NAME} con Python {py_version} Embeddable (PSF)...")
    print("============================================================\n")

    embed_zip = _download_embeddable_python(py_version)
    final_dist = ROOT / "dist" / APP_NAME
    if final_dist.exists():
        shutil.rmtree(final_dist)

    runtime_dir = final_dist / "runtime"
    site_packages = runtime_dir / "Lib" / "site-packages"
    app_dir = final_dist / "app"
    assets_out = final_dist / "assets"

    runtime_dir.mkdir(parents=True, exist_ok=True)
    site_packages.mkdir(parents=True, exist_ok=True)
    app_dir.mkdir(parents=True, exist_ok=True)
    assets_out.mkdir(parents=True, exist_ok=True)

    # 1. Extraer Python Embeddable oficial (firmado por Python Software Foundation)
    with zipfile.ZipFile(embed_zip, "r") as zf:
        zf.extractall(runtime_dir)

    # 2. Configurar python3XX._pth para cargar app/, app/GarlicTransfer/ y site-packages
    pth_files = sorted(runtime_dir.glob("python*._pth"))
    if not pth_files:
        print("[ERROR] No se encontró archivo python*._pth en el paquete embeddable.")
        return 1
    pth_path = pth_files[0]
    first_line = pth_path.read_text(encoding="utf-8").splitlines()[0].strip()
    pth_path.write_text(
        "\n".join(
            [
                first_line,
                ".",
                "..",
                r"..\app",
                r"..\app\GarlicTransfer",
                r"Lib\site-packages",
                "import site",
                "",
            ]
        ),
        encoding="utf-8",
    )

    # 3. Instalar ruedas binarias oficiales de PyPI para la versión embeddable
    major_minor = ".".join(py_version.split(".")[:2])
    pip_cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--only-binary=:all:",
        "--platform",
        "win_amd64",
        "--implementation",
        "cp",
        "--python-version",
        major_minor,
        "--target",
        str(site_packages),
        "cryptography>=42.0",
        "psutil>=5.9",
    ]
    print("  [pip] Instalando ruedas oficiales (cryptography, psutil)...")
    res = subprocess.run(pip_cmd, cwd=str(ROOT))
    if res.returncode != 0:
        return res.returncode

    for pycache in site_packages.rglob("__pycache__"):
        shutil.rmtree(pycache, ignore_errors=True)

    # 4. Copiar paquete ps5_media_extractor y GarlicTransfer (solo código necesario)
    ignore_fn = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "tests", ".git")
    shutil.copytree(
        ROOT / "ps5_media_extractor",
        app_dir / "ps5_media_extractor",
        ignore=ignore_fn,
    )
    shutil.copytree(
        poc_dir,
        app_dir / "GarlicTransfer" / "poc",
        ignore=ignore_fn,
    )
    data_dir = garlic_dir / "data"
    if data_dir.is_dir():
        shutil.copytree(data_dir, app_dir / "GarlicTransfer" / "data", ignore=ignore_fn)

    for pattern in ("*.tsv", "*.json"):
        for fpath in garlic_dir.glob(pattern):
            if fpath.is_file() and fpath.name.lower() not in (
                "config.json",
                "package.json",
                "package-lock.json",
                "tsconfig.json",
            ):
                shutil.copyfile(fpath, app_dir / "GarlicTransfer" / fpath.name)

    shutil.copyfile(icon_file, assets_out / "icon.ico")

    # 5. Crear lanzador limpio (sin consola y sin binarios sin firma)
    launcher = final_dist / f"{APP_NAME}.bat"
    launcher.write_text(
        "@echo off\r\n"
        "setlocal\r\n"
        'cd /d "%~dp0"\r\n'
        'if not exist "%~dp0runtime\\pythonw.exe" (\r\n'
        "    echo [ERROR] No se encontro runtime\\pythonw.exe. Descomprime el ZIP completo.\r\n"
        "    pause\r\n"
        "    exit /b 1\r\n"
        ")\r\n"
        'start "" "%~dp0runtime\\pythonw.exe" -m ps5_media_extractor.desktop_app\r\n',
        encoding="ascii",
    )

    # 6. Smoke test automático con el propio runtime empaquetado
    print("\n  [test] Ejecutando smoke test dentro del runtime portable...")
    smoke = subprocess.run(
        [
            str(runtime_dir / "python.exe"),
            "-c",
            (
                "import ps5_media_extractor, cryptography, psutil, sqlite3, "
                "poc.dt_discovery, poc.dt_source; "
                "from ps5_media_extractor.web_ui import _web_assets_dir; "
                "assert (_web_assets_dir() / 'index.html').is_file(); "
                "print('  [OK] Runtime verificado:', ps5_media_extractor.__app_name__, ps5_media_extractor.__version__)"
            ),
        ],
        cwd=str(final_dist),
    )
    return smoke.returncode


def _build_with_nuitka(
    poc_dir: Path,
    web_dir: Path,
    garlic_dir: Path,
    icon_file: Path,
    use_msvc: bool = False,
) -> int:
    try:
        import nuitka  # noqa: F401
    except ImportError:
        print(
            "[ERROR] Nuitka no está instalado. Instálalo con:  pip install nuitka zstandard"
        )
        return 1

    from ps5_media_extractor import __version__

    parts = [int(p) for p in __version__.split(".") if p.isdigit()]
    while len(parts) < 4:
        parts.append(0)
    v_str = ".".join(str(x) for x in parts[:4])

    nuitka_out = ROOT / "build" / "nuitka_out"
    if nuitka_out.exists():
        shutil.rmtree(nuitka_out)

    cmd = [
        sys.executable,
        "-m",
        "nuitka",
        "--standalone",
        "--assume-yes-for-downloads",
        "--windows-console-mode=disable",
        f"--windows-icon-from-ico={icon_file}",
        "--company-name=PS5 DirectLAN",
        "--product-name=PS5 DirectLAN",
        f"--file-version={v_str}",
        f"--product-version={v_str}",
        "--file-description=PS5 DirectLAN - Transferencia LAN sin Jailbreak",
        "--copyright=GPL-3.0-or-later",
        "--include-package=cryptography",
        "--include-package=psutil",
        f"--include-data-dir={web_dir}=ps5_media_extractor/web",
        f"--include-data-dir={poc_dir}=poc",
        f"--include-data-dir={poc_dir}=GarlicTransfer/poc",
        f"--output-dir={nuitka_out}",
        f"--output-filename={APP_NAME}.exe",
    ]
    if use_msvc:
        cmd.append("--msvc=latest")

    for py_file in sorted(poc_dir.rglob("*.py")):
        if "__pycache__" in py_file.parts or "tests" in py_file.parts:
            continue
        rel = py_file.relative_to(garlic_dir).with_suffix("")
        mod_parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
        if mod_parts:
            cmd.append(f"--include-module={'.'.join(mod_parts)}")

    data_dir = garlic_dir / "data"
    if data_dir.is_dir():
        cmd.append(f"--include-data-dir={data_dir}=GarlicTransfer/data")

    for pattern in ("*.tsv", "*.json"):
        for fpath in garlic_dir.glob(pattern):
            if fpath.is_file() and fpath.name.lower() not in (
                "config.json",
                "package.json",
                "package-lock.json",
                "tsconfig.json",
            ):
                cmd.append(f"--include-data-files={fpath}=GarlicTransfer/{fpath.name}")

    cmd.append(str(ENTRY_STUB))

    nuitka_env = os.environ.copy()
    existing_pp = nuitka_env.get("PYTHONPATH", "")
    nuitka_env["PYTHONPATH"] = (
        f"{garlic_dir}{os.pathsep}{existing_pp}" if existing_pp else str(garlic_dir)
    )

    print("============================================================")
    print(f"  Compilando {APP_NAME}.exe con Nuitka (modo portable)...")
    print("============================================================\n")
    result = subprocess.run(cmd, cwd=str(ROOT), env=nuitka_env)
    if result.returncode != 0:
        return result.returncode

    generated_dist = nuitka_out / f"{ENTRY_STUB.stem}.dist"
    final_dist = ROOT / "dist" / APP_NAME
    if final_dist.exists():
        shutil.rmtree(final_dist)
    final_dist.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(generated_dist), str(final_dist))
    return 0


def _build_with_pyinstaller(
    poc_dir: Path,
    web_dir: Path,
    garlic_dir: Path,
    icon_file: Path,
    version_file: Path,
) -> int:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print(
            "[ERROR] PyInstaller no está instalado. Instálalo con:  pip install pyinstaller"
        )
        return 1

    sep = os.pathsep
    add_data: list[str] = [
        f"{poc_dir}{sep}GarlicTransfer/poc",
        f"{web_dir}{sep}ps5_media_extractor/web",
    ]
    data_dir = garlic_dir / "data"
    if data_dir.is_dir():
        add_data.append(f"{data_dir}{sep}GarlicTransfer/data")
    for pattern in ("*.tsv", "*.json"):
        for fpath in garlic_dir.glob(pattern):
            if fpath.is_file() and fpath.name.lower() not in (
                "config.json",
                "package.json",
                "package-lock.json",
                "tsconfig.json",
            ):
                add_data.append(f"{fpath}{sep}GarlicTransfer")

    if (ROOT / "LICENSE").is_file():
        add_data.append(f"{ROOT / 'LICENSE'}{sep}.")

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        APP_NAME,
        "--icon",
        str(icon_file),
        "--version-file",
        str(version_file),
        "--collect-submodules",
        "cryptography",
        "--collect-submodules",
        "psutil",
        "--hidden-import",
        "sqlite3",
        "--hidden-import",
        "zipfile",
        "--hidden-import",
        "ipaddress",
    ]
    for item in add_data:
        cmd.extend(["--add-data", item])
    cmd.append(str(ENTRY_STUB))

    print("============================================================")
    print(f"  Compilando {APP_NAME}.exe con PyInstaller (modo portable)...")
    print("============================================================\n")
    return subprocess.run(cmd, cwd=str(ROOT)).returncode


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Empaqueta PS5 DirectLAN en formato portable."
    )
    parser.add_argument(
        "--backend",
        choices=("embeddable", "nuitka", "pyinstaller"),
        default="embeddable",
        help="Empaquetador a usar (por defecto: embeddable).",
    )
    parser.add_argument(
        "--py-version",
        default=DEFAULT_EMBED_PY_VERSION,
        help=f"Versión de Python Embeddable a descargar (por defecto: {DEFAULT_EMBED_PY_VERSION}).",
    )
    parser.add_argument(
        "--msvc",
        action="store_true",
        help="Forzar MSVC (--msvc=latest) al compilar con Nuitka.",
    )
    args = parser.parse_args()

    garlic_dir = ROOT / "GarlicTransfer"
    poc_dir = garlic_dir / "poc"
    if not poc_dir.is_dir():
        print(f"[ERROR] No se encontró {poc_dir}")
        return 1

    web_dir = ROOT / "ps5_media_extractor" / "web"
    if not (web_dir / "index.html").is_file():
        print(f"[ERROR] No se encontró {web_dir / 'index.html'}")
        return 1

    icon_file = generate_default_icon(ICON_PATH)

    if args.backend == "embeddable":
        rc = _build_with_embeddable(
            poc_dir, garlic_dir, icon_file, py_version=args.py_version
        )
        entry_display = f"{APP_NAME}.bat"
    else:
        version_file = generate_version_file(VERSION_FILE)
        ENTRY_STUB.parent.mkdir(parents=True, exist_ok=True)
        ENTRY_STUB.write_text(
            "from ps5_media_extractor.desktop_app import main\n"
            "if __name__ == '__main__':\n"
            "    raise SystemExit(main())\n",
            encoding="utf-8",
        )
        if args.backend == "nuitka":
            rc = _build_with_nuitka(
                poc_dir, web_dir, garlic_dir, icon_file, use_msvc=args.msvc
            )
        else:
            rc = _build_with_pyinstaller(
                poc_dir, web_dir, garlic_dir, icon_file, version_file
            )
        entry_display = f"{APP_NAME}.exe"

    if rc != 0:
        return rc

    dist_dir = ROOT / "dist" / APP_NAME
    for doc_name in ("LICENSE", "README.md", "SECURITY.md"):
        src = ROOT / doc_name
        if src.is_file():
            shutil.copyfile(src, dist_dir / doc_name)

    print("\n============================================================")
    print("  [OK] Empaquetado completado")
    print(f"  Lanzador : {dist_dir / entry_display}")
    print("============================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
