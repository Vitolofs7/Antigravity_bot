from __future__ import annotations

import atexit
import ctypes
import logging
import os
from pathlib import Path
import sys

import httpx
from telegram import BotCommand, LinkPreviewOptions
from telegram.error import Conflict, NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from src.agy_runner import AgyRunner
from src.config import BotConfig, load_config
from src.handlers import BotController
from src.state import BotState

logger = logging.getLogger(__name__)


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _acquire_pid_file(pid_file: Path) -> None:
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    my_pid = os.getpid()
    if pid_file.exists():
        try:
            old_pid = int(pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            old_pid = 0
        if old_pid and old_pid != my_pid and _is_pid_running(old_pid):
            raise RuntimeError(
                f"Ya hay otra instancia del bot ejecutándose (PID {old_pid}). "
                "Ciérrala o ejecuta stop_bot.bat antes de abrir una nueva."
            )

    pid_file.write_text(str(my_pid), encoding="utf-8")

    def _cleanup() -> None:
        try:
            if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(my_pid):
                pid_file.unlink(missing_ok=True)
        except OSError:
            pass

    atexit.register(_cleanup)


def _build_http_request(pool_size: int) -> HTTPXRequest:
    limits = httpx.Limits(
        max_connections=pool_size,
        max_keepalive_connections=min(16, pool_size),
        keepalive_expiry=20.0,
    )
    transport = httpx.AsyncHTTPTransport(
        retries=3,
        local_address="0.0.0.0",
        limits=limits,
    )
    return HTTPXRequest(
        connection_pool_size=pool_size,
        connect_timeout=20.0,
        read_timeout=30.0,
        write_timeout=30.0,
        pool_timeout=15.0,
        media_write_timeout=60.0,
        httpx_kwargs={"transport": transport},
    )


async def _handle_telegram_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if isinstance(err, Conflict):
        logger.error(
            "Conflicto en Telegram: hay otra instancia del bot abierta con el mismo token. "
            "Cierra la otra ventana o ejecuta stop_bot.bat."
        )
        return
    if isinstance(err, (TimedOut, NetworkError)):
        logger.warning("Microcorte temporal de red con Telegram (%s). Reintentando...", err)
        return
    logger.exception("Error no controlado al procesar actualización de Telegram:", exc_info=err)


def build_application(config: BotConfig) -> Application:
    try:
        config.projects_root.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    forbidden: tuple[Path, ...] = (
        (config.bot_dir,) if (config.bot_dir is not None and not config.allow_self_edit) else ()
    )
    state = BotState.load(
        state_file=config.state_file,
        default_project=None,
        allowed_root=config.projects_root,
        forbidden_dirs=forbidden,
    )
    runner = AgyRunner(
        agy_bin=config.agy_bin,
        app_data_dir=config.app_data_dir,
        timeout_sec=config.task_timeout_sec,
    )
    controller = BotController(config=config, state=state, runner=runner)

    async def post_init(app: Application) -> None:
        try:
            await app.bot.set_my_commands(
                [
                    BotCommand("start", "Panel de control y estado actual"),
                    BotCommand("projects", "Cambiar de carpeta / proyecto"),
                    BotCommand("mode", "Cambiar modo (Plan, Auto, Total)"),
                    BotCommand("model", "Elegir modelo de IA según la tarea"),
                    BotCommand("history", "Retomar conversaciones guardadas"),
                    BotCommand("usage", "Ver cuota restante y estado del PC"),
                    BotCommand("new", "Iniciar conversación limpia"),
                    BotCommand("clear", "Borrar mensajes del chat y reiniciar hilo"),
                    BotCommand("diff", "Ver cambios Git en el proyecto"),
                    BotCommand("captura", "Capturar pantalla del PC"),
                    BotCommand("stop", "Detener la tarea en curso"),
                ]
            )
        except (TimedOut, NetworkError) as exc:
            logger.warning("No se pudo actualizar el menú de comandos al iniciar (%s).", exc)

    app = (
        Application.builder()
        .token(config.bot_token)
        .defaults(Defaults(link_preview_options=LinkPreviewOptions(is_disabled=True)))
        .request(_build_http_request(pool_size=32))
        .get_updates_request(_build_http_request(pool_size=4))
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler(["start", "status", "help"], controller.handle_start))
    app.add_handler(
        CommandHandler(["projects", "project", "proyecto", "proyectos"], controller.handle_projects)
    )
    app.add_handler(CommandHandler(["mode", "modo"], controller.handle_mode))
    app.add_handler(CommandHandler(["model", "modelo", "models"], controller.handle_model))
    app.add_handler(
        CommandHandler(["history", "historial", "conversations"], controller.handle_history)
    )
    app.add_handler(CommandHandler(["usage", "cuota", "pc"], controller.handle_usage))
    app.add_handler(CommandHandler(["new", "nueva"], controller.handle_new))
    app.add_handler(CommandHandler(["clear", "limpiar", "cls"], controller.handle_clear))
    app.add_handler(CommandHandler(["diff", "git"], controller.handle_diff))
    app.add_handler(CommandHandler(["captura", "screenshot"], controller.handle_screenshot))
    app.add_handler(CommandHandler(["stop", "cancel"], controller.handle_stop))
    app.add_handler(CallbackQueryHandler(controller.handle_callback))
    app.add_handler(
        MessageHandler(filters.Document.ALL | filters.PHOTO, controller.handle_attachment)
    )
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, controller.handle_prompt))
    app.add_error_handler(_handle_telegram_error)

    return app


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            reconf(encoding="utf-8", errors="replace")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    try:
        config = load_config()
        _acquire_pid_file(config.state_file.parent / "bot.pid")
    except (ValueError, RuntimeError) as exc:
        print(f"\n[ERROR DE INICIO] {exc}\n", file=sys.stderr)
        sys.exit(1)

    if config.allowed_user_id is None:
        print(
            "\n[MODO PRIMER ARRANQUE] TELEGRAM_ALLOWED_USER_ID está vacío.\n"
            "Envía /start a tu bot desde Telegram y mira ESTA CONSOLA: aquí aparecerá tu ID numérico\n"
            "para pegarlo en .env (el bot no responde en Telegram hasta configurarlo).\n"
        )
    else:
        print(
            f"\n[OK] Bot de Antigravity conectado (usuario autorizado: {config.allowed_user_id}).\n"
            f"Raíz permitida: {config.projects_root}\n"
            "Esperando tareas desde Telegram... (Pulsa Ctrl+C para detener)\n"
        )

    app = build_application(config)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
