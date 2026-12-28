# PS5 DirectLAN

Aplicación de escritorio para Windows 10/11 que permite transferir **capturas 4K/HDR**, **videoclips**, **copias de seguridad versionadas de partidas (PS5/PS4)** y **restaurar partidas por red local (LAN)** en consolas **PlayStation 5 originales (sin Jailbreak ni USB)**.

Funciona sobre el protocolo interno *Data Transfer* de PS5 en modo **solo lectura** para extracción y respaldos, manteniendo el módulo de restauración aislado aparte con verificación estricta **SHA-256**.

---

## Características principales

* **Galería 4K/HDR sin USB:** lista y descarga selectivamente capturas (`.jxr`, `.png`, `.jpg`) y videos (`.webm`, `.mp4`) por juego, tipo, favoritos o rango de fechas, organizados en `<Juego>/Capturas` y `<Juego>/Videos`.
* **Conversor local `.jxr` HDR → PNG/JPG:** decodifica capturas 4K HDR con WIC nativo de Windows y *tone-mapping* Reinhard preservando la fecha original (sin dependencias externas).
* **Respaldo incremental de partidas (PS5/PS4):** descarga partidas y perfiles de usuario con manifiesto `.ps5backup.json` (hashes SHA-256) e historial rotativo en `_Historial/*.zip`.
* **Restauración aislada (PS5/PS4):** verifica la integridad SHA-256 en tiempo real (archivo por archivo antes de restaurar) y construye un *staging* temporal limpio; soporta remapeo automático por **PSN Account ID** (útil tras formatear o cambiar de consola) y exige confirmación explícita antes de abrir puertos LAN.
* **Laboratorio GarlicSaves integrado:** descifrado, cifrado y *resign* de partidas directamente desde la interfaz.
* **Auditoría de almacenamiento:** inspecciona el espacio ocupado por juegos, capturas y partidas desde `metadata.db`.
* **Cierre limpio:** envía `DisconnectPS5 (0x94)` al desconectar o cerrar la ventana para liberar el servicio de la consola.

---

## ¿Por qué se pide vincular GarlicSaves en PS5 sin Jailbreak?

Sony cifra la sesión de *Data Transfer* (TCP 1004/1005) con llaves derivadas por hardware de PS5 (`ppr_derive`). Un PC no puede calcular esas llaves por sí solo:

* **PS5 sin Jailbreak (stock):** basta una cuenta **gratuita** de [GarlicSaves](https://garlicsaves.com/) únicamente para resolver ese intercambio de llaves de unos pocos bytes. **Tus fotos, videos y partidas nunca suben a internet** (salvo que uses manualmente las herramientas de la pestaña *5. GarlicSaves*); toda la transferencia viaja directo por tu LAN.
* **PS5 con Jailbreak:** puedes apuntar a un **Oráculo Local** en tu red desde *7. Ajustes* sin cuenta externa.
* **Herramientas offline:** el conversor `.jxr`, la verificación SHA-256 y la auditoría en caché funcionan sin conexión.

---

## Instalación y uso

### Opción A: Versión portable para Windows (recomendada)

1. Descarga `PS5_DirectLAN-vX.Y.Z-win64-portable.zip` desde la sección **[Releases](../../releases)**.
2. *(Opcional)* Comprueba la integridad del archivo contra `SHA256SUMS.txt`:

   ```powershell
   Get-FileHash .\PS5_DirectLAN-v1.0.0-win64-portable.zip -Algorithm SHA256
   ```

3. Descomprime la carpeta completa (manteniendo `runtime/`, `app/` y `PS5_DirectLAN.bat` juntos) y ejecuta **`PS5_DirectLAN.bat`**.
4. Sigue el asistente de configuración inicial (vincula GarlicSaves o configura tu Oráculo Local y elige tus carpetas de destino).

### Opción B: Ejecutar desde código fuente (Python 3.10+)

```powershell
git clone --recurse-submodules [https://github.com/SrFrank47/PS5-DirectLAN.git](https://github.com/SrFrank47/PS5-DirectLAN.git)
cd PS5-DirectLAN
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
ps5-directlan-gui
```

También incluye CLI directa (`ps5-directlan --help`) y verificación offline de respaldos:

```powershell
python -m ps5_media_extractor restore --verify
python -m ps5_media_extractor restore --dry-run
```

---

## Empaquetar tu propia versión portable

El proyecto incluye un script de empaquetado portable que usa **Python Embeddable oficial (PSF)** por defecto (y mantiene **Nuitka** o **PyInstaller** como opciones secundarias):

```powershell
python build_exe.py                          # Python Embeddable oficial (predeterminado, genera PS5_DirectLAN.bat)
python build_exe.py --py-version 3.13.2      # Opcional: especifica versión de Python Embeddable
python build_exe.py --backend nuitka         # Opcional: compila PS5_DirectLAN.exe con Nuitka
python build_exe.py --backend pyinstaller    # Opcional: compila PS5_DirectLAN.exe con PyInstaller
```

---

## Seguridad y verificación del paquete portable

La distribución portable para Windows incluye el runtime oficial **Python Embeddable** descargado directamente desde `python.org` (firmado digitalmente por la **Python Software Foundation**), las ruedas oficiales de PyPI (`cryptography`, `psutil`) y el código fuente `.py` auditable en texto plano dentro de `app/`, sin ejecutables compilados sin firma.

* Cada Release incluye **`SHA256SUMS.txt`** generado automáticamente por GitHub Actions para comprobar la integridad del `.zip`.
* Si Windows muestra un aviso inicial de SmartScreen al abrir `PS5_DirectLAN.bat` por ser un archivo descargado de internet, puedes verificar el hash del `.zip` o revisar el contenido del `.bat` con cualquier editor de texto antes de ejecutarlo.

---

## Agradecimientos y licencia

* Basado en la investigación del protocolo *Data Transfer* y primitivas de **[GarlicTransfer](https://github.com/earthonion/GarlicTransfer)** y los servicios de **[GarlicSaves](https://garlicsaves.com/)**.
* Distribuido bajo licencia **GNU General Public License v3.0 o posterior (`GPL-3.0-or-later`)**. Consulta el archivo [`LICENSE`](LICENSE) para más detalles.
