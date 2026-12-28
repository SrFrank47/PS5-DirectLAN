# Seguridad y privacidad — PS5 DirectLAN

## Principios de diseño

1. **Separación estricta entre lectura y escritura:**

   * La conexión principal (`media_transfer.py` y `save_backup.py`) opera en modo **solo lectura** contra la PS5 y siempre cierra la sesión con `DisconnectPS5 (0x94)`.
   * La restauración (`save_restore.py`) vive en un módulo aislado, valida el hash **SHA-256** de cada archivo contra `.ps5backup.json`, arma un *staging* temporal sin tocar los backups originales y exige confirmación explícita del usuario antes de abrir puertos.

2. **Interfaz web local autenticada:**

   * El servidor embebido escucha exclusivamente en `127.0.0.1` en un puerto efímero aleatorio (inaccesible desde otros equipos de la LAN).
   * Todas las rutas `/api/*` requieren el token de sesión aleatorio (`X-PS5-Token`) generado en cada arranque.

3. **Puertos de red utilizados:**

   * **Modo solo lectura (extracción y backups):** cliente saliente hacia la PS5 en `UDP 1006` (DDP), `TCP 1004` (comandos) y `TCP 1005` (datos). No abre puertos de escucha en la LAN.
   * **Modo restauración (aislado):** abre temporalmente `UDP 1006` y `TCP 1004/1005` en la LAN únicamente mientras el servidor de restauración está activo y se cierra automáticamente al terminar o cancelar.

4. **Tráfico externo y datos locales:**

   * Las capturas, videos y respaldos de partidas se transfieren **exclusivamente por red local (LAN)** entre la PS5 y el PC.
   * En modo *GarlicSaves Remoto*, solo se envían peticiones de derivación de llave de sesión (`ppr_derive`) a `https://garlicsaves.com` (o los archivos que el usuario decida enviar manualmente desde la pestaña *5. GarlicSaves*).
   * Las credenciales y ajustes locales se guardan únicamente en `ps5_media_data/` (excluido por `.gitignore`).

## Reportar vulnerabilidades

Si encuentras un problema de seguridad (por ejemplo, manejo inseguro de rutas, exposición de tokens o validación de archivos), abre un aviso privado mediante **GitHub Security Advisories** en este repositorio en lugar de un *Issue* público.