# Antigravity Telegram Bot (`antigravity_bot`)

Bot privado en Python para enviar tareas a **Google Antigravity (`agy.exe`)** desde el móvil cuando estás fuera de casa, seguir en tiempo real qué herramientas ejecuta y revisar los resultados (respuesta, archivos modificados, `git diff` y capturas de pantalla de tu PC).

---

## Puesta en marcha en 3 minutos

### Paso 1: Crear tu bot en Telegram
1. Abre Telegram y habla con **[@BotFather](https://t.me/BotFather)**.
2. Envía `/newbot`, ponle un nombre y un `@username` terminado en `bot`.
3. Copia el **token** que te entrega (formato `123456789:ABCdef...`).

### Paso 2: Configurar `.env` y obtener tu ID de usuario
1. Abre el archivo `.env` en esta carpeta y pega tu token en `TELEGRAM_BOT_TOKEN=...`.
2. Haz doble clic en **`start_bot.bat`**.
3. Abre tu bot en Telegram y pulsa **Iniciar** (`/start`).
4. Como `TELEGRAM_ALLOWED_USER_ID` aún está vacío, verás tu **ID numérico de Telegram impreso en la consola local de tu PC** (el bot no responde en Telegram hasta configurarlo para no exponer información a terceros).
5. Pega ese número en `TELEGRAM_ALLOWED_USER_ID=` dentro de `.env`, cierra la ventana y vuelve a lanzar **`start_bot.bat`** (o **`start_bot_hidden.vbs`** si quieres dejarlo oculto en segundo plano; para apagarlo en segundo plano usa **`stop_bot.bat`**).

---

## Comandos disponibles en Telegram

| Comando | Qué hace |
|---|---|
| `/start` o `/status` | Muestra proyecto activo, conversación, modo actual y panel de botones rápidos. |
| `/projects` | Muestra botones con las subcarpetas permitidas dentro de `PROJECTS_ROOT_DIR` (`Desktop\Proyectos`). También puedes enviar `/project nombre_subcarpeta`. |
| `/mode` | Cambia entre **📋 Plan** (solo analiza y ofrece botón `▶️ Ejecutar Plan`) y **⚡ Auto (Sandbox)** *(por defecto)*. El modo **🔓 Total** está deshabilitado por defecto (`ALLOW_YOLO_MODE=false`) y, si se habilita, vuelve automáticamente a `Auto` tras 1 turno. |
| `/model` (o `/modelo`) | Abre el selector paginado con todos los modelos disponibles en tu cuenta de Antigravity (Gemini 4 Carbon/Neon/Hydrogen, Claude Sonnet/Opus, etc.) o vuelve a **Automático**. |
| `/history` (o `/historial`) | Lista tus conversaciones guardadas en Antigravity (incluidas las empezadas en el PC) para retomar cualquiera desde el móvil. |
| `/usage` (o `/cuota`) | Muestra barras de cuota restante de tus modelos (Gemini y Claude/GPT) junto con la RAM y espacio libre en disco de tu PC. |
| `/new` | Empieza una conversación limpia desde cero en el proyecto actual. |
| `/clear` (o `/limpiar`) | Borra los mensajes recientes de la pantalla de Telegram y reinicia la conversación. |
| `/diff` | Muestra `git status` y resumen de cambios, con botón para descargar el `.diff` completo. |
| `/captura` | Toma una captura de pantalla de tu PC en ese instante y te la envía al chat. |
| `/stop` | Detiene inmediatamente la tarea de Antigravity en ejecución. |
| **Texto / Fotos / Archivos** | Cualquier mensaje normal o archivo adjunto se envía como tarea a Antigravity sobre el proyecto activo, manteniendo el hilo de conversación. |

---

## Opciones de seguridad en `.env`

- `PROJECTS_ROOT_DIR`: Jaula estricta de directorios (por defecto `%USERPROFILE%\Desktop\Proyectos`). No se permite salir de esta ruta ni seguir enlaces simbólicos.
- `ALLOW_SELF_EDIT=false`: Impide seleccionar o modificar la propia carpeta `antigravity_bot` desde Telegram para proteger `.env` y el código del bot.
- `ALLOW_YOLO_MODE=false`: Oculta y bloquea `--dangerously-skip-permissions`. Si se cambia a `true`, solo dura **1 turno** y vuelve automáticamente a `Auto (Sandbox)`.
- `ENABLE_SCREENSHOTS=true`: Permite activar o desactivar `/captura` (las capturas se procesan en memoria RAM sin escribirse nunca en disco).
- `MAX_ATTACHMENT_MB=10`: Límite máximo de tamaño de adjuntos, con creación automática de `.antigravity_inbox/.gitignore` y limpieza de archivos de más de 24h.

---

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
