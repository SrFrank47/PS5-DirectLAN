**Nivel 3 completado:** las 13 pruebas unitarias pasaron en 0.048 s (`OK`). Cerramos con el **Nivel 4**: documentación pública (`README.md` y `SECURITY.md`), configuración limpia de `GarlicTransfer` como submódulo de Git y publicación del primer Release `v1.0.0` en GitHub.

---

## 1. Actualizar `README.md`

Reemplaza **`D:\Dev\Workspace\PS5 Media\README.md`** con esta documentación pensada para usuarios finales y desarrolladores:

```markdown
# PS5 DirectLAN

Aplicación de escritorio para Windows 10/11 que permite transferir **capturas 4K/HDR**, **videoclips**, **copias de seguridad versionadas de partidas (PS5/PS4)** y **restaurar partidas por red local (LAN)** en consolas **PlayStation 5 originales (sin Jailbreak ni USB)**.

Funciona sobre el protocolo interno *Data Transfer* de PS5 en modo **100 % solo lectura** para extracción y respaldos, manteniendo el módulo de restauración aislado aparte con verificación estricta **SHA-256**.

---

## Características principales

- **Galería 4K/HDR sin USB:** lista y descarga selectivamente capturas (`.jxr`, `.png`, `.jpg`) y videos (`.webm`, `.mp4`) por juego, tipo, favoritos o rango de fechas, organizados en `<Juego>/Capturas` y `<Juego>/Videos`.
- **Conversor local `.jxr` HDR → PNG/JPG:** decodifica capturas 4K HDR con WIC nativo de Windows y *tone-mapping* Reinhard preservando la fecha original (sin dependencias externas).
- **Respaldo incremental de partidas (PS5/PS4):** descarga partidas y perfiles de usuario con manifiesto `.ps5backup.json` (hashes SHA-256) e historial rotativo en `_Historial/*.zip`.
- **Restauración aislada (PS5/PS4):** verifica la integridad SHA-256 antes de construir un *staging* temporal limpio; soporta remapeo automático por **PSN Account ID** (útil tras formatear o cambiar de consola) y exige confirmación explícita antes de abrir puertos LAN.
- **Laboratorio GarlicSaves integrado:** descifrado, cifrado y *resign* de partidas directamente desde la interfaz.
- **Auditoría de almacenamiento:** inspecciona el espacio ocupado por juegos, capturas y partidas desde `metadata.db`.
- **Cierre limpio garantizado:** envía siempre `DisconnectPS5 (0x94)` al desconectar o cerrar la ventana.

---

## ¿Por qué se pide vincular GarlicSaves en PS5 sin Jailbreak?

Sony cifra la sesión de *Data Transfer* (TCP 1004/1005) con llaves derivadas por hardware de PS5 (`ppr_derive`). Un PC no puede calcular esas llaves por sí solo:

- **PS5 sin Jailbreak (stock):** basta una cuenta **gratuita** de [GarlicSaves](https://garlicsaves.com/) únicamente para resolver ese intercambio de llaves de unos pocos bytes. **Tus fotos, videos y partidas nunca suben a internet** (salvo que uses manualmente las herramientas de la pestaña *5. GarlicSaves*); toda la transferencia viaja directo por tu LAN.
- **PS5 con Jailbreak:** puedes apuntar a un **Oráculo Local** en tu red desde *7. Ajustes* sin cuenta externa.
- **Herramientas offline:** el conversor `.jxr`, la verificación SHA-256 y la auditoría en caché funcionan sin conexión.

---

## Instalación y uso

### Opción A: Versión portable para Windows (recomendada)

1. Descarga `PS5_DirectLAN-vX.Y.Z-win64-portable.zip` desde la sección **[Releases](../../releases)**.
2. *(Opcional)* Comprueba la integridad del archivo contra `SHA256SUMS.txt`:
   ```powershell
   Get-FileHash .\PS5_DirectLAN-v1.0.0-win64-portable.zip -Algorithm SHA256
   ```
3. Descomprime la carpeta y ejecuta **`PS5_DirectLAN.exe`**.
4. Sigue el asistente de configuración inicial (vincula GarlicSaves o configura tu Oráculo Local y elige tus carpetas de destino).

### Opción B: Ejecutar desde código fuente (Python 3.10+)

```powershell
git clone --recurse-submodules [https://github.com/](https://github.com/)SrFrank47/PS5-DirectLAN.git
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

## Compilar tu propio ejecutable

El proyecto incluye script de empaquetado portable con **Nuitka** (predeterminado) o **PyInstaller**:

```powershell
pip install -e ".[build]"
python -m unittest discover -s tests -v
python build_exe.py                  # Nuitka (--backend nuitka)
python build_exe.py --backend pyinstaller
```

---

## Nota sobre SmartScreen y falsos positivos de antivirus

Los binarios publicados en **Releases** se compilan de forma automática y reproducible mediante **GitHub Actions** directamente desde este código fuente, junto con su `SHA256SUMS.txt`. Al ser un proyecto open-source sin certificado comercial de firma de código (Authenticode), Windows SmartScreen o modelos heurísticos de *Machine Learning* (`!ml`) pueden mostrar una advertencia en versiones recién publicadas. Si prefieres no ejecutar el binario precompilado, puedes auditar el código y ejecutarlo desde Python o compilarlo tú mismo con `python build_exe.py`.

---

## Agradecimientos y licencia

- Basado en la investigación del protocolo *Data Transfer* y primitivas de **[GarlicTransfer](https://github.com/earthonion/GarlicTransfer.git)** y los servicios de **[GarlicSaves](https://garlicsaves.com/)**.
- Distribuido bajo licencia **GNU General Public License v3.0 o posterior (`GPL-3.0-or-later`)**. Consulta el archivo [`LICENSE`](LICENSE) para más detalles.
```

---

## 2. Crear `SECURITY.md`

Documenta de forma transparente qué puertos abre la app, qué tráfico sale a internet y cómo se aísla la escritura.

Crea **`D:\Dev\Workspace\PS5 Media\SECURITY.md`**:

```markdown
# Seguridad y privacidad — PS5 DirectLAN

## Principios de diseño

1. **Separación estricta entre lectura y escritura:**
   - La conexión principal (`media_transfer.py` y `save_backup.py`) opera en modo **solo lectura** contra la PS5 y siempre cierra la sesión con `DisconnectPS5 (0x94)`.
   - La restauración (`save_restore.py`) vive en un módulo aislado, valida el hash **SHA-256** de cada archivo contra `.ps5backup.json`, arma un *staging* temporal sin tocar los backups originales y exige confirmación explícita del usuario antes de abrir puertos.

2. **Interfaz web local autenticada:**
   - El servidor embebido escucha exclusivamente en `127.0.0.1` en un puerto efímero aleatorio (inaccesible desde otros equipos de la LAN).
   - Todas las rutas `/api/*` requieren el token de sesión aleatorio (`X-PS5-Token`) generado en cada arranque.

3. **Puertos de red utilizados:**
   - **Modo solo lectura (extracción y backups):** cliente saliente hacia la PS5 en `UDP 1006` (DDP), `TCP 1004` (comandos) y `TCP 1005` (datos). No abre puertos de escucha en la LAN.
   - **Modo restauración (aislado):** abre temporalmente `UDP 1006` y `TCP 1004/1005` en la LAN únicamente mientras el servidor de restauración está activo y se cierra automáticamente al terminar o cancelar.

4. **Tráfico externo y datos locales:**
   - Las capturas, videos y respaldos de partidas se transfieren **exclusivamente por red local (LAN)** entre la PS5 y el PC.
   - En modo *GarlicSaves Remoto*, solo se envían peticiones de derivación de llave de sesión (`ppr_derive`) a `https://garlicsaves.com` (o los archivos que el usuario decida enviar manualmente desde la pestaña *5. GarlicSaves*).
   - Las credenciales y ajustes locales se guardan únicamente en `ps5_media_data/` (excluido por `.gitignore`).

## Reportar vulnerabilidades

Si encuentras un problema de seguridad (por ejemplo, manejo inseguro de rutas, exposición de tokens o validación de archivos), abre un aviso privado mediante **GitHub Security Advisories** en este repositorio en lugar de un *Issue* público.
```

---

## 3. Preparar Git, configurar `GarlicTransfer` como submódulo y auditar antes del `push`

Antes de subir nada, revisamos si ya existe un `.git` en la raíz, limpiamos archivos temporales y dejamos `GarlicTransfer` enlazado como submódulo real (para que `actions/checkout` con `submodules: recursive` funcione en GitHub Actions).

Ejecuta primero este bloque de diagnóstico desde **`D:\Dev\Workspace\PS5 Media`** (no sube nada todavía):

```powershell
# 1. Asegurar que dist_nuitka/ y release_out/ estén en .gitignore
$gi = Get-Content .gitignore -Raw
foreach ($entry in @('dist_nuitka/', 'release_out/')) {
    if ($gi -notmatch [regex]::Escape($entry)) {
        Add-Content -Path .gitignore -Value $entry
    }
}

# 2. Borrar restos de compilaciones previas fuera de git
Remove-Item -Path 'PS5_DirectLAN.spec', 'dist_nuitka', 'release_out' -Recurse -Force -ErrorAction SilentlyContinue

# 3. Verificar estado actual de Git en la raíz y URL real de GarlicTransfer
Write-Host "--- Git en raíz ---"
Test-Path .git
Write-Host "--- URL de GarlicTransfer ---"
git -C GarlicTransfer remote -v
```
