# Diseño: Bot de Telegram para Control Remoto de Antigravity (`antigravity_bot`)

**Fecha:** 2026-12-06  
**Estado:** Pendiente de aprobación del usuario  
**Ubicación del proyecto:** `C:\Users\<usuario>\Desktop\Proyectos\antigravity_bot`

---

## 1. Intención y el Porqué

El objetivo es disponer de un bot privado en Telegram que permita al propietario encargar tareas de programación y automatización a **Google Antigravity** desde el móvil cuando no está en casa, así como supervisar en tiempo real qué acciones está ejecutando en el PC y revisar los resultados obtenidos (respuesta del agente, archivos modificados, diffs de código y capturas de pantalla opcionales).

---

## 2. Objetivos, No-Objetivos y Anti-Objetivos

### Objetivos (Goals)
1. **Envío de tareas y conversación continua:** Enviar instrucciones en lenguaje natural desde Telegram (incluyendo fotos o documentos adjuntos descargados localmente para que el agente los inspeccione) manteniendo el hilo de conversación (`conversation_id`) entre mensajes o permitiendo iniciar uno nuevo (`/new`).
2. **Gestión de proyectos desde el móvil:** Cambiar de carpeta/proyecto de trabajo desde Telegram (`/projects`), navegando o seleccionando directorios configurados sin tocar el PC.
3. **Visibilidad en vivo de las acciones:** Mostrar un mensaje de progreso que se actualiza en vivo mientras Antigravity trabaja (indicando herramientas ejecutadas, archivos leídos/editados o comandos lanzados) y un botón inline `[⏹ Detener]` para abortar la ejecución en cualquier momento.
4. **Inspección clara de resultados:** Al terminar cada turno, entregar:
   - La respuesta final de Antigravity (dividida automáticamente en varios mensajes o adjuntada como `.md` si supera los 4096 caracteres de Telegram).
   - Un resumen compacto de cambios en el workspace (si es repositorio Git, `git status --short` y `git diff --stat`, con botón para descargar/ver el `git diff` completo).
   - Comando bajo demanda `/captura` (`/screenshot`) para recibir una captura de pantalla actual del escritorio Windows cuando se quiera comprobar un resultado visual.
5. **Control flexible de autonomía (`/mode`):** Permitir alternar con botones entre modos de ejecución adaptados a estar fuera de casa:
   - **Plan (`plan`):** Antigravity analiza y propone el plan sin modificar código; al finalizar ofrece un botón `[▶️ Ejecutar Plan]` para lanzarlo en modo Auto sobre la misma conversación.
   - **Auto (`auto`, por defecto):** Ejecuta ediciones en el workspace y comandos dentro del sandbox de forma autónoma sin quedarse esperando confirmaciones en el PC.
   - **Total (`yolo` / `--dangerously-skip-permissions`):** Modo sin restricciones bajo selección explícita del usuario para tareas que necesiten red o instalaciones fuera del sandbox.
6. **Seguridad cerrada al propietario:** Autorizar únicamente el `TELEGRAM_ALLOWED_USER_ID` configurado.

### No-Objetivos (Non-Goals)
- **No es multiusuario ni un servicio cloud:** Corre como proceso local en el PC Windows del usuario usando *long polling* saliente hacia Telegram (sin abrir puertos en el router ni configurar túneles/webhooks).
- **No es un escritorio remoto interactivo:** No emula clics de ratón ni pulsaciones de teclado sobre la ventana de Antigravity IDE.
- **No intercepta permisos individuales a mitad de comando:** Se descartó el protocolo persistente `acp` en favor de ejecuciones por turno con `stream-json` y modos `plan`/`auto`.

### Anti-Objetivos (Qué haría fracasar el proyecto aunque funcione técnicamente)
- **Bloqueos silenciosos:** Que `agy.exe` se quede congelado esperando un `[y/N]` en una consola oculta cuando el usuario está fuera de casa. Todo subproceso se lanza en modo no interactivo (`-p`, `stdin=DEVNULL`) y con timeout de seguridad configurable.
- **Exposición de seguridad:** Que un tercero que encuentre el bot en Telegram pueda ejecutar comandos o leer archivos del PC, o que se filtren tokens en logs/mensajes.
- **Bloqueo por Rate Limit de Telegram (`HTTP 429`):** Editar el mensaje de progreso por cada token recibido del stream; las actualizaciones en vivo deben agruparse con *throttling* (máximo 1 edición cada ~2 segundos y solo si cambió el contenido visible).
- **Corrupción por tareas solapadas:** Lanzar dos procesos de escritura simultáneos sobre el mismo proyecto si el usuario manda dos mensajes seguidos sin esperar.

---

## 3. Restricciones del Entorno

- **Sistema Operativo:** Windows (rutas Win32, procesos hijo con codificación explícita UTF-8 para evitar errores `cp1252`, terminación limpia de árbol de procesos en Windows al cancelar).
- **Motor de Antigravity disponible:** `%USERPROFILE%\.gemini\bin\agy.exe` (v2.38.0+).
- **Runtime:** Python 3.12+ / 3.14 (usando entorno virtual `.venv` propio dentro del proyecto).
- **Límites de Telegram:** Mensajes de texto limitados a 4096 caracteres UTF-8; captions a 1024 caracteres; límite práctico de edición de un mismo mensaje de ~20-30 ediciones/minuto.

---

## 4. Enfoques Considerados

| Enfoque | Descripción | Pros | Contras | Decisión |
|---|---|---|---|---|
| **1. Python Bot + `agy.exe -p --output-format stream-json`** | Invocación asíncrona por turno reanudando sesión con `--conversation <id>` y leyendo eventos NDJSON en tiempo real. | Robusto fuera de casa, funciona con el IDE abierto o cerrado, sin estado colgado entre turnos, soporta modos `plan` y `auto` nativos. | No pausa a mitad de un turno para aprobar un comando aislado (se cubre con el flujo `Plan -> Ejecutar`). | **Elegido** |
| **2. Python Bot + `agy.exe acp` (JSON-RPC stdio)** | Servidor ACP persistente con intercepción de callbacks de permisos individuales. | Botones `Permitir / Denegar` en cada comando individual. | Mayor fragilidad de estado persistente y riesgo de tareas pausadas horas si no hay cobertura en el móvil. | Descartado |
| **3. Conexión exclusiva a `ConversationService` del IDE** | Peticiones HTTP+JSON al Language Server interno de la ventana abierta del IDE. | Conversaciones visibles en vivo en la barra lateral de la ventana activa. | Exige tener siempre la ventana del IDE abierta, descubrir puerto/token dinámico en cada arranque y ofrece peor stream de herramientas. | Descartado |

---

## 5. Arquitectura y Comportamiento Detallado

### 5.1 Decisiones Acordadas con el Usuario
- Uso de la **Opción 1**: bot propio en Python conectado a `agy.exe` mediante streaming por turnos (`--output-format stream-json`).
- Restricción de acceso exclusiva al `user_id` de Telegram del propietario.
- Selección de proyecto/carpeta desde Telegram y continuidad del hilo de conversación.
- Progreso en vivo de las acciones en Telegram + entrega de resultados al terminar (respuesta final + cambios en archivos/`git diff` + posibilidad de captura de pantalla).

### 5.2 Decisiones Técnicas Propuestas (Propuestas del Diseñador)
1. **Librería de Telegram (`python-telegram-bot` v21+ async):** Basada en `asyncio` puro, muy estable en Python 3.14 sobre Windows, con manejo integrado de `RetryAfter` y botones inline (`InlineKeyboardMarkup`).
2. **Compartición opcional de conversaciones con Antigravity IDE:** Configurar por defecto `ANTIGRAVITY_APP_DATA_DIR=%USERPROFILE%\.gemini\antigravity` (ajustable en `.env`) al invocar `agy.exe`, de modo que utilice las mismas credenciales, plugins y almacén de conversaciones que ya tiene el usuario en su equipo (evitando tener que volver a autenticarse en un directorio aparte).
3. **Ejecución y Parser de `stream-json` tolerante a cambios:**
   - Comando base por turno:
     - Modo **Plan**: `agy.exe -p <prompt> --output-format stream-json --mode plan [--conversation <id>] [--model <model>]` ejecutado con `cwd=<proyecto_activo>`.
     - Modo **Auto**: `agy.exe -p <prompt> --output-format stream-json --mode auto --sandbox [--conversation <id>] [--model <model>]` con `cwd=<proyecto_activo>`.
     - Modo **Total**: `agy.exe -p <prompt> --output-format stream-json --dangerously-skip-permissions [--conversation <id>] [--model <model>]` con `cwd=<proyecto_activo>`.
   - El lector asíncrono procesa `stdout` línea por línea (NDJSON):
     - Extrae `conversation_id` en cuanto aparezca (en eventos iniciales o en `result`) y lo persiste para que los siguientes mensajes continúen el mismo hilo.
     - Registra eventos de herramientas/pasos (lectura/edición de archivos, comandos, subagentes) para mostrar las últimas 5-8 acciones en el mensaje de estado en vivo.
     - Acumula los fragmentos de texto (`text_delta` / texto final en `result`) para construir la respuesta definitiva.
     - Si una línea no es JSON válido (logs de diagnóstico) o el esquema varía en futuras versiones de `agy`, no rompe la ejecución: guarda logs en `stderr`/buffer de diagnóstico y extrae cualquier campo de texto reconocible.
4. **Control de concurrencia y cancelación limpia en Windows:**
   - Solo se ejecuta 1 turno de `agy.exe` a la vez. Si llega un mensaje mientras hay una tarea corriendo, el bot responde indicando qué tarea está en curso y ofrece el botón `[⏹ Detener actual]`.
   - Al pulsar `[⏹ Detener]` o enviar `/stop`, se mata el árbol completo del proceso en Windows (`taskkill /F /T /PID <pid>` si `process.terminate()` no basta en 3 segundos) para no dejar subprocesos huérfanos.
5. **Persistencia local ligera (`data/state.json`):**
   - Guarda: proyecto activo actual, mapa `{ruta_proyecto: ultimo_conversation_id}`, lista de carpetas recientes/favoritas, modo actual (`plan` | `auto` | `yolo`) y modelo opcional seleccionado.
   - Sin necesidad de base de datos externa.
6. **Comandos y Flujo de Interfaz en Telegram:**
   - `/start` y `/status`: Muestra panel resumen (proyecto actual, conversación activa, modo actual, si hay tarea en ejecución) con botones rápidos.
   - `/projects` (o `/proyecto`): Lista subcarpetas dentro de `PROJECTS_ROOT_DIR` (p. ej. `%USERPROFILE%\Desktop\Proyectos`, configurable en `.env`) más cambio por nombre (`/project <subcarpeta>`), con botones para cambiar de proyecto con un toque.
   - `/new`: Limpia el `conversation_id` activo del proyecto actual para empezar una tarea limpia desde cero.
   - `/mode`: Selector con botones inline (`📋 Plan`, `⚡ Auto (Sandbox)`, `🔓 Total`).
   - `/diff`: Muestra `git status --short` y `git diff --stat`, con botón `[📄 Descargar .diff]` que envía el parche completo como archivo si hay cambios.
   - `/captura` (`/screenshot`): Toma captura del monitor principal usando `Pillow` (`ImageGrab.grab()`) y la envía como foto comprimida o documento al chat.
   - `/stop`: Cancela el turno en ejecución.
   - **Mensajes de texto / fotos / archivos:** Cualquier mensaje normal se envía como tarea al proyecto activo. Si adjunta una imagen o archivo, el bot lo guarda en `<proyecto>/.antigravity_inbox/<archivo>` (o carpeta temporal) y añade su ruta e instrucciones al prompt para que Antigravity pueda leerlo.
7. **Arranque cómodo en Windows:**
   - Incluir `setup.ps1` (crea `.venv` e instala dependencias) y `start_bot.bat` / `start_bot_hidden.vbs` (o tarea programada opcional) para dejar el bot encendido fácilmente antes de salir de casa, más un comando sencillo para obtener el propio `user_id` en el primer arranque si aún no está relleno en `.env`.

### 5.3 Estructura del Proyecto Propuesta
```text
antigravity_bot/
├── .env.example
├── .gitignore
├── requirements.txt
├── setup.ps1
├── start_bot.bat
├── README.md
├── src/
│   ├── __init__.py
│   ├── main.py            # Punto de entrada y registro de handlers
│   ├── config.py          # Carga y validación de .env
│   ├── auth.py            # Middleware/decorador de whitelist por user_id
│   ├── state.py           # Persistencia JSON (proyecto, conversación, modo)
│   ├── agy_runner.py      # Ejecución async de agy.exe, parser NDJSON y cancelación
│   ├── git_utils.py       # Resumen de git status / git diff para resultados
│   ├── screen_utils.py    # Captura de pantalla en Windows (Pillow ImageGrab)
│   ├── formatters.py      # Troceo seguro de Markdown/texto >4096 chars y throttling
│   └── handlers.py        # Comandos, mensajes, adjuntos y callbacks de botones
└── tests/
    ├── test_agy_runner.py
    ├── test_formatters.py
    └── test_state.py
```

### 5.4 Qué Queda a Criterio del Implementador (Builder)
- El diseño exacto de los textos/iconos de los botones inline y mensajes de ayuda en español.
- Los intervalos finos de *debounce/throttling* de edición en Telegram (entre 1.5 s y 2.5 s) y el formato visual del bloque de progreso.
- Cómo formatear mensajes largos (envío en trozos limpios por salto de línea/bloque de código con fallback a texto plano si el Markdown de la respuesta del modelo tiene etiquetas sin cerrar).
- Los tests unitarios concretos con fixtures simulados de `stream-json`.
