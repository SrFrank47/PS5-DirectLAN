#!/usr/bin/env python3
"""
Fase B: Utilidades de escritorio nativas para Windows 10/11 (cero dependencias externas).

- pick_folder_dialog(): selector nativo de carpetas de Windows (tkinter en subproceso
  para evitar bloqueos de hilo + fallback a PowerShell FolderBrowserDialog).
- scan_jxr_captures(): localiza capturas 4K HDR (.jxr) descargadas en la Galería.
- convert_jxr_batch(): convierte .jxr (scRGB HDR) a PNG o JPG estándar (sRGB 8-bit)
  usando el decodificador nativo WIC de Windows (PresentationCore) con tone-mapping
  Reinhard y conservación de fecha original.

GPL-3.0-or-later
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Callable, Optional
from . import is_compiled_app

CONVERTED_FOLDER_NAME = "Capturas_Convertidas"

_WIN_POWERSHELL = (
    Path(os.environ.get("SystemRoot", r"C:\Windows"))
    / "System32"
    / "WindowsPowerShell"
    / "v1.0"
    / "powershell.exe"
)


def _powershell_bin() -> str:
    if _WIN_POWERSHELL.is_file():
        return str(_WIN_POWERSHELL)
    return "powershell.exe"


def _creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


# ---------------------------------------------------------------------------
# 1. Selector nativo de carpetas de Windows
# ---------------------------------------------------------------------------


def pick_folder_dialog(
    initial_dir: str = "", title: str = "Selecciona una carpeta"
) -> str:
    """
    Abre el diálogo nativo de selección de carpeta y devuelve la ruta elegida
    (o cadena vacía si el usuario canceló).
    """
    init_path = ""
    if initial_dir and initial_dir.strip():
        cand = Path(initial_dir).expanduser()
        if cand.is_dir():
            init_path = str(cand.resolve())

    # Intento 1: tkinter en subproceso aislado (abre el diálogo moderno de Windows 11)
    if not is_compiled_app() and Path(sys.executable).name.lower() != "pythonw.exe":


        tk_code = (
            "import sys, tkinter as tk; from tkinter import filedialog\n"
            "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True)\n"
            "kw = {'title': sys.argv[1], 'mustexist': True}\n"
            "if len(sys.argv) > 2 and sys.argv[2]: kw['initialdir'] = sys.argv[2]\n"
            "print(filedialog.askdirectory(**kw) or '')\n"
            "r.destroy()\n"
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-c", tk_code, title, init_path],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                creationflags=_creation_flags(),
            )
            if proc.returncode == 0:
                chosen = proc.stdout.strip()
                return str(Path(chosen)) if chosen else ""
        except Exception:
            pass

    # Intento 2 (fallback universal en Windows y ejecutables PyInstaller): PowerShell WinForms
    if os.name == "nt":
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms\n"
            "[System.Windows.Forms.Application]::EnableVisualStyles()\n"
            "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog\n"
            "$dlg.Description = $env:PS5_DLG_TITLE\n"
            "$dlg.UseDescriptionForTitle = $true\n"
            "if ($env:PS5_DLG_INIT -and (Test-Path -LiteralPath $env:PS5_DLG_INIT)) { $dlg.SelectedPath = $env:PS5_DLG_INIT }\n"
            "$owner = New-Object System.Windows.Forms.Form -Property @{ TopMost = $true; ShowInTaskbar = $false }\n"
            "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Write-Output $dlg.SelectedPath }\n"
            "$owner.Dispose(); $dlg.Dispose()\n"
        )
        env = os.environ.copy()
        env["PS5_DLG_TITLE"] = title
        env["PS5_DLG_INIT"] = init_path
        proc = subprocess.run(
            [_powershell_bin(), "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=300,
            creationflags=_creation_flags(),
        )
        chosen = proc.stdout.strip()
        return str(Path(chosen)) if chosen else ""

    raise RuntimeError("No hay diálogo gráfico de carpetas disponible en este sistema.")


# ---------------------------------------------------------------------------
# 2. Escaneo y conversión local de capturas 4K HDR (.jxr -> .png / .jpg)
# ---------------------------------------------------------------------------


def _converted_destination(jxr_path: Path, fmt: str) -> Path:
    ext = ".jpg" if fmt.lower() in ("jpg", "jpeg") else ".png"
    parent = jxr_path.parent
    # Si está en <Juego>/Capturas/<archivo>.jxr -> guardar en <Juego>/Capturas_Convertidas/<archivo>.png
    if parent.name.lower() == "capturas":
        out_dir = parent.parent / CONVERTED_FOLDER_NAME
    else:
        out_dir = parent / CONVERTED_FOLDER_NAME
    return out_dir / (jxr_path.stem + ext)


def scan_jxr_captures(media_root: Path, fmt: str = "png") -> dict:
    """Escanea todos los .jxr descargados en media_root y calcula cuántos faltan por convertir."""
    root = Path(media_root).expanduser().resolve()
    if not root.is_dir():
        return {"total_jxr": 0, "already_converted": 0, "pending": 0, "games": []}

    jxr_files = sorted(
        p for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".jxr"
    )
    by_game: dict[str, dict] = {}
    converted_count = 0

    for fpath in jxr_files:
        rel_parts = fpath.relative_to(root).parts
        game_name = rel_parts[0] if len(rel_parts) >= 2 else "Raíz"
        dst = _converted_destination(fpath, fmt)
        done = dst.is_file() and dst.stat().st_size > 0
        if done:
            converted_count += 1
        g = by_game.setdefault(
            game_name, {"game": game_name, "total": 0, "converted": 0, "pending": 0}
        )
        g["total"] += 1
        if done:
            g["converted"] += 1
        else:
            g["pending"] += 1

    games = sorted(by_game.values(), key=lambda x: (-x["pending"], x["game"].lower()))
    return {
        "total_jxr": len(jxr_files),
        "already_converted": converted_count,
        "pending": len(jxr_files) - converted_count,
        "games": games,
    }


_PS_JXR_CONVERTER = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -ReferencedAssemblies @('PresentationCore', 'WindowsBase', 'System.Xaml') -TypeDefinition @"
using System;
using System.IO;
using System.Windows;
using System.Windows.Media;
using System.Windows.Media.Imaging;

public static class Ps5JxrConverter {
    private static byte LinearToSrgbByte(float c) {
        if (float.IsNaN(c) || c <= 0.0f) return 0;
        if (c >= 1.0f) return 255;
        float s = (c <= 0.0031308f)
            ? (12.92f * c)
            : (1.055f * (float)Math.Pow(c, 1.0 / 2.4) - 0.055f);
        int v = (int)Math.Round(s * 255.0f);
        if (v < 0) v = 0;
        if (v > 255) v = 255;
        return (byte)v;
    }

    public static void ConvertFile(string srcPath, string dstPath, string format, int quality) {
        BitmapFrame frame;
        using (var fs = File.OpenRead(srcPath)) {
            var decoder = new WmpBitmapDecoder(fs, BitmapCreateOptions.PreservePixelFormat, BitmapCacheOption.OnLoad);
            frame = decoder.Frames[0];
        }

        // Decodificar a scRGB lineal float (RGBA128Float) para aplicar tone-mapping HDR -> SDR
        var floatBmp = new FormatConvertedBitmap(frame, PixelFormats.Rgba128Float, null, 0.0);
        int width = floatBmp.PixelWidth;
        int height = floatBmp.PixelHeight;
        int floatStride = width * 16;
        float[] srcFloats = new float[width * height * 4];
        floatBmp.CopyPixels(srcFloats, floatStride, 0);

        byte[] dstPixels = new byte[width * height * 4];
        const float invWhiteSq = 1.0f / 36.0f; // White point ~6.0 scRGB (~480 nits)

        for (int i = 0; i < srcFloats.Length; i += 4) {
            float r = srcFloats[i];
            float g = srcFloats[i + 1];
            float b = srcFloats[i + 2];
            if (r < 0.0f) r = 0.0f;
            if (g < 0.0f) g = 0.0f;
            if (b < 0.0f) b = 0.0f;

            // Reinhard extendido preservando luminancia y saturación de color
            float lum = 0.2126f * r + 0.7152f * g + 0.0722f * b;
            if (lum > 1e-6f) {
                float newLum = (lum * (1.0f + lum * invWhiteSq)) / (1.0f + lum);
                float scale = newLum / lum;
                r *= scale;
                g *= scale;
                b *= scale;
            }

            // BGRA32 para WPF
            dstPixels[i]     = LinearToSrgbByte(b);
            dstPixels[i + 1] = LinearToSrgbByte(g);
            dstPixels[i + 2] = LinearToSrgbByte(r);
            dstPixels[i + 3] = 255;
        }

        var sdrBmp = BitmapSource.Create(
            width, height, 96.0, 96.0,
            PixelFormats.Bgra32, null, dstPixels, width * 4
        );

        string parentDir = Path.GetDirectoryName(dstPath);
        if (!string.IsNullOrEmpty(parentDir)) Directory.CreateDirectory(parentDir);

        string tmpPath = dstPath + ".tmp";
        try {
            BitmapEncoder encoder;
            if (format.Equals("jpg", StringComparison.OrdinalIgnoreCase) || format.Equals("jpeg", StringComparison.OrdinalIgnoreCase)) {
                var jpg = new JpegBitmapEncoder();
                jpg.QualityLevel = Math.Max(50, Math.Min(100, quality));
                encoder = jpg;
            } else {
                encoder = new PngBitmapEncoder();
            }
            encoder.Frames.Add(BitmapFrame.Create(sdrBmp));
            using (var outFs = File.Create(tmpPath)) {
                encoder.Save(outFs);
            }
            if (File.Exists(dstPath)) File.Delete(dstPath);
            File.Move(tmpPath, dstPath);
            File.SetLastWriteTimeUtc(dstPath, File.GetLastWriteTimeUtc(srcPath));
        } catch {
            if (File.Exists(tmpPath)) {
                try { File.Delete(tmpPath); } catch {}
            }
            throw;
        }
    }
}
"@

$items = Get-Content -LiteralPath $env:PS5_JXR_JOBS -Raw -Encoding UTF8 | ConvertFrom-Json
if ($items -isnot [System.Array]) { $items = @($items) }
$fmt = $env:PS5_JXR_FMT
$qual = [int]$env:PS5_JXR_QUAL
$total = $items.Count
$i = 0
foreach ($it in $items) {
    $i++
    try {
        [Ps5JxrConverter]::ConvertFile($it.src, $it.dst, $fmt, $qual)
        Write-Output "OK|$i|$total|$($it.name)"
    } catch {
        Write-Output "ERR|$i|$total|$($it.name)|$($_.Exception.Message)"
    }
}
"""


def convert_jxr_batch(
    media_root: Path,
    *,
    fmt: str = "png",
    quality: int = 92,
    game_filter: Optional[str] = None,
    overwrite: bool = False,
    cancel_event: Optional[threading.Event] = None,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
    on_log: Optional[Callable[[str], None]] = None,
) -> dict:
    """Convierte capturas .jxr de media_root a PNG o JPG usando WIC nativo de Windows."""
    if os.name != "nt":
        raise RuntimeError(
            "La conversión nativa WIC de .jxr solo está disponible en Windows 10/11."
        )

    log = on_log or (lambda m: None)
    prog = on_progress or (lambda done, total, name: None)
    root = Path(media_root).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"La carpeta multimedia no existe: {root}")

    fmt_clean = "jpg" if fmt.lower() in ("jpg", "jpeg") else "png"
    jxr_files = sorted(
        p for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".jxr"
    )
    if game_filter and game_filter.strip():
        needle = game_filter.strip().casefold()
        jxr_files = [
            p
            for p in jxr_files
            if len(p.relative_to(root).parts) >= 2
            and p.relative_to(root).parts[0].casefold() == needle
        ]

    jobs: list[dict] = []
    skipped = 0
    for src in jxr_files:
        dst = _converted_destination(src, fmt_clean)
        if not overwrite and dst.is_file() and dst.stat().st_size > 0:
            skipped += 1
            continue
        jobs.append({"src": str(src), "dst": str(dst), "name": src.name})

    if not jobs:
        return {"converted": 0, "skipped": skipped, "errors": []}

    converted = 0
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="ps5_jxr_") as tmp:
        jobs_json = Path(tmp) / "jobs.json"
        ps_file = Path(tmp) / "convert.ps1"
        jobs_json.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
        ps_file.write_text(_PS_JXR_CONVERTER, encoding="utf-8")

        env = os.environ.copy()
        env["PS5_JXR_JOBS"] = str(jobs_json)
        env["PS5_JXR_FMT"] = fmt_clean
        env["PS5_JXR_QUAL"] = str(max(50, min(100, int(quality))))

        log(
            f"Iniciando conversión de {len(jobs)} captura(s) 4K HDR (.jxr) a {fmt_clean.upper()}..."
        )
        proc = subprocess.Popen(
            [
                _powershell_bin(),
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ps_file),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            bufsize=1,
            creationflags=_creation_flags(),
        )
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                if cancel_event is not None and cancel_event.is_set():
                    proc.terminate()
                    break
                line = raw.strip()
                if line.startswith("OK|"):
                    _, idx_s, tot_s, name = line.split("|", 3)
                    converted += 1
                    prog(int(idx_s), int(tot_s), name)
                elif line.startswith("ERR|"):
                    parts = line.split("|", 4)
                    name = parts[3] if len(parts) > 3 else "?"
                    err_msg = parts[4] if len(parts) > 4 else "error desconocido"
                    errors.append(f"{name}: {err_msg}")
                    log(f"Error convirtiendo {name}: {err_msg}")
                    if len(parts) > 2 and parts[1].isdigit() and parts[2].isdigit():
                        prog(int(parts[1]), int(parts[2]), name)
            _, stderr_txt = proc.communicate(timeout=15)
            if proc.returncode not in (0, None) and not (
                cancel_event and cancel_event.is_set()
            ):
                if stderr_txt.strip():
                    errors.append(stderr_txt.strip()[:300])
        finally:
            if proc.poll() is None:
                proc.kill()

    return {"converted": converted, "skipped": skipped, "errors": errors}
