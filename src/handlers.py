from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import ctypes
import html
import io
import logging
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Any
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import ContextTypes

from src.agy_runner import (
    AgyBusyError,
    AgyRunner,
    DEFAULT_FALLBACK_MODELS,
    ModelOption,
    QuotaEntry,
    SavedConversation,
)
from src.auth import check_access
from src.config import BotConfig
from src.formatters import (
    MODE_LABELS,
    ProgressThrottler,
    format_completion_header_html,
    format_file_button_label,
    format_file_diff_html,
    format_git_summary_html,
    format_history_button_label,
    format_history_menu_html,
    format_mode_menu_html,
    format_model_menu_html,
    format_panel_html,
    format_progress_message,
    format_projects_menu_html,
    format_response_chunks,
    format_usage_html,
    strip_html_tags,
)
from src.git_utils import GitSummary, inspect_git_changes
from src.screen_utils import capture_screen_bytes
from src.state import BotState, ExecutionMode

logger = logging.getLogger(__name__)

EXEC_PLAN_PROMPT = (
    "Ejecuta ahora el plan acordado paso a paso sobre el proyecto y verifica que todo funcione."
)

MAX_INLINE_DIFF_FILES = 6
MODELS_PER_PAGE = 8
HISTORY_PER_PAGE = 6


def _get_pc_stats(workspace: Path) -> tuple[float | None, float | None, float | None]:
    ram_used_gb: float | None = None
    ram_total_gb: float | None = None
    disk_free_gb: float | None = None

    try:
        usage = shutil.disk_usage(workspace if workspace.exists() else Path.cwd())
        disk_free_gb = usage.free / (1024**3)
    except OSError:
        pass

    if sys.platform == "win32":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                ram_total_gb = stat.ullTotalPhys / (1024**3)
                ram_used_gb = (stat.ullTotalPhys - stat.ullAvailPhys) / (1024**3)
        except Exception:
            pass

    return ram_used_gb, ram_total_gb, disk_free_gb


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return cleaned or "adjunto.bin"


def _stop_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Detener tarea", callback_data="stop_run")]])


def _main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📁 Proyectos", callback_data="menu_projects"),
                InlineKeyboardButton("⚙️ Modo", callback_data="menu_modes"),
            ],
            [
                InlineKeyboardButton("🧠 Modelo", callback_data="menu_models"),
                InlineKeyboardButton("💬 Historial", callback_data="menu_history"),
            ],
            [
                InlineKeyboardButton("📝 Cambios", callback_data="show_diff"),
                InlineKeyboardButton("📊 Cuota", callback_data="show_usage"),
            ],
            [
                InlineKeyboardButton("📸 Captura", callback_data="take_screen"),
                InlineKeyboardButton("🆕 Nueva", callback_data="new_conv"),
            ],
            [
                InlineKeyboardButton("🧹 Limpiar chat", callback_data="clear_chat"),
            ],
        ]
    )


def _usage_keyboard(include_back: bool = True) -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton("🔄 Actualizar", callback_data="refresh_usage")]
    if include_back:
        row.insert(0, InlineKeyboardButton("⬅️ Panel", callback_data="menu_home"))
    return InlineKeyboardMarkup([row])


def _quick_response_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🏠 Panel", callback_data="open_panel"),
                InlineKeyboardButton("📝 Cambios", callback_data="show_diff"),
                InlineKeyboardButton("📸 Captura", callback_data="take_screen"),
            ]
        ]
    )


def _plan_actions_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("▶️ Ejecutar este Plan en Auto", callback_data="exec_plan")],
            [
                InlineKeyboardButton("🏠 Panel", callback_data="open_panel"),
                InlineKeyboardButton("🆕 Descartar", callback_data="new_conv"),
            ],
        ]
    )


def _mode_keyboard(
    current_mode: str,
    include_back: bool = True,
    allow_yolo: bool = False,
) -> InlineKeyboardMarkup:
    def label(m: str, title: str) -> str:
        prefix = "✅ " if current_mode == m else ""
        return f"{prefix}{title}"

    rows = [
        [InlineKeyboardButton(label("plan", "📋 Plan (propone antes)"), callback_data="mode:plan")],
        [InlineKeyboardButton(label("auto", "⚡ Auto (Sandbox)"), callback_data="mode:auto")],
    ]
    if allow_yolo:
        rows.append(
            [
                InlineKeyboardButton(
                    label("yolo", "🔓 Total (1 turno, sin restricciones)"),
                    callback_data="mode:yolo",
                )
            ]
        )
    if include_back:
        rows.append([InlineKeyboardButton("⬅️ Volver al panel", callback_data="menu_home")])
    return InlineKeyboardMarkup(rows)


def _git_summary_keyboard(summary: GitSummary) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx, fc in enumerate(summary.files[:MAX_INLINE_DIFF_FILES]):
        rows.append(
            [InlineKeyboardButton(format_file_button_label(fc), callback_data=f"diff_file:{idx}")]
        )

    action_row: list[InlineKeyboardButton] = []
    if summary.full_diff:
        action_row.append(InlineKeyboardButton("📄 .diff completo", callback_data="dl_diff"))
    action_row.append(InlineKeyboardButton("🔄 Actualizar", callback_data="refresh_diff"))
    rows.append(action_row)
    rows.append(
        [
            InlineKeyboardButton("🏠 Panel", callback_data="open_panel"),
            InlineKeyboardButton("📸 Captura", callback_data="take_screen"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def _file_diff_keyboard(index: int, total: int, has_full_diff: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if total > 1:
        prev_idx = (index - 1) % total
        next_idx = (index + 1) % total
        rows.append(
            [
                InlineKeyboardButton("◀️ Anterior", callback_data=f"diff_file:{prev_idx}"),
                InlineKeyboardButton("Siguiente ▶️", callback_data=f"diff_file:{next_idx}"),
            ]
        )
    bottom = [InlineKeyboardButton("⬅️ Todos los cambios", callback_data="diff_back")]
    if has_full_diff:
        bottom.append(InlineKeyboardButton("📄 .diff", callback_data="dl_diff"))
    rows.append(bottom)
    return InlineKeyboardMarkup(rows)


async def _safe_edit_html(
    msg_obj: Any,
    html_text: str,
    plain_fallback: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if msg_obj is None:
        return
    try:
        await msg_obj.edit_text(html_text, reply_markup=reply_markup, parse_mode=ParseMode.HTML)
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            return
        try:
            await msg_obj.edit_text(
                plain_fallback if plain_fallback is not None else strip_html_tags(html_text),
                reply_markup=reply_markup,
            )
        except TelegramError as fallback_exc:
            logger.debug("No se pudo editar mensaje en modo texto plano: %s", fallback_exc)
    except TelegramError as exc:
        logger.debug("No se pudo editar mensaje de estado en Telegram: %s", exc)


async def _safe_query_edit_html(
    query: Any,
    html_text: str,
    plain_fallback: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await query.edit_message_text(
            html_text, reply_markup=reply_markup, parse_mode=ParseMode.HTML
        )
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            return
        try:
            await query.edit_message_text(
                plain_fallback if plain_fallback is not None else strip_html_tags(html_text),
                reply_markup=reply_markup,
            )
        except TelegramError as fallback_exc:
            logger.debug("Ignorando error en fallback de callback: %s", fallback_exc)
    except TelegramError as exc:
        logger.debug("Ignorando error al editar callback en Telegram: %s", exc)


class BotController:
    def __init__(self, config: BotConfig, state: BotState, runner: AgyRunner | Any) -> None:
        self.config = config
        self.state = state
        self.runner = runner
        self._prompt_gate = asyncio.Lock()
        self._retry_base_delay = 1.0
        self._last_git_summary: dict[Path, GitSummary] = {}
        self._models_cache: list[ModelOption] = list(DEFAULT_FALLBACK_MODELS)
        self._models_loaded = False
        self._history_cache: list[SavedConversation] = []

    @property
    def _is_busy(self) -> bool:
        return bool(self.runner.is_running or self._prompt_gate.locked())

    async def _authorize(self, update: Update) -> bool:
        user = update.effective_user
        uid = user.id if user else None
        msg = update.effective_message
        chat = getattr(update, "effective_chat", None) or getattr(msg, "chat", None)
        chat_type = getattr(chat, "type", "private") if chat is not None else "private"
        chat_id = getattr(chat, "id", None) if chat is not None else None

        status = check_access(
            uid,
            self.config.allowed_user_id,
            chat_type=chat_type,
            chat_id=chat_id,
        )

        if status == "allowed":
            mid = getattr(msg, "message_id", None) if msg is not None else None
            if isinstance(mid, int):
                self.state.record_message_ids([mid])
            return True

        if status == "bootstrap":
            if uid is not None:
                logger.warning(
                    "[PRIMER ARRANQUE] Mensaje recibido en consola local. Tu TELEGRAM_ALLOWED_USER_ID=%s "
                    "(copia este número en .env y reinicia el bot; no se responde en Telegram por seguridad).",
                    uid,
                )
            return False

        logger.warning("Acceso denegado a user_id=%s (chat_type=%s, chat_id=%s)", uid, chat_type, chat_id)
        return False

    def _resolve_model_label(self, model_id: str | None) -> str | None:
        if not model_id:
            return None
        for opt in self._models_cache:
            if opt.id == model_id:
                return opt.label
        return model_id

    async def _ensure_models(self, force_refresh: bool = False) -> list[ModelOption]:
        list_fn = getattr(self.runner, "list_models", None)
        if callable(list_fn) and (force_refresh or not self._models_loaded):
            fetched = await list_fn(force_refresh=force_refresh)
            if fetched:
                self._models_cache = list(fetched)
            self._models_loaded = True
        return self._models_cache

    def _build_models_keyboard(
        self,
        models: list[ModelOption],
        page: int = 0,
        include_back: bool = True,
    ) -> tuple[int, int, InlineKeyboardMarkup]:
        total = max(1, (len(models) + MODELS_PER_PAGE - 1) // MODELS_PER_PAGE)
        safe_page = max(0, min(page, total - 1))
        start = safe_page * MODELS_PER_PAGE
        end = start + MODELS_PER_PAGE

        current = self.state.model
        auto_prefix = "✅ " if current is None else ""
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    f"{auto_prefix}🔄 Automático (Por defecto)",
                    callback_data="mreset",
                )
            ]
        ]

        for idx in range(start, min(end, len(models))):
            opt = models[idx]
            prefix = "✅ " if current == opt.id else "🧠 "
            rows.append([InlineKeyboardButton(f"{prefix}{opt.label}", callback_data=f"msel:{idx}")])

        if total > 1:
            prev_page = (safe_page - 1) % total
            next_page = (safe_page + 1) % total
            rows.append(
                [
                    InlineKeyboardButton("◀️ Ant.", callback_data=f"mpage:{prev_page}"),
                    InlineKeyboardButton(f"{safe_page + 1}/{total}", callback_data=f"mpage:{safe_page}"),
                    InlineKeyboardButton("Sig. ▶️", callback_data=f"mpage:{next_page}"),
                ]
            )

        bottom: list[InlineKeyboardButton] = [
            InlineKeyboardButton("🔄 Recargar", callback_data="mrefresh")
        ]
        if include_back:
            bottom.insert(0, InlineKeyboardButton("⬅️ Panel", callback_data="menu_home"))
        rows.append(bottom)
        return safe_page, total, InlineKeyboardMarkup(rows)

    def _find_model_page(self, models: list[ModelOption], model_id: str | None) -> int:
        if not model_id:
            return 0
        for idx, opt in enumerate(models):
            if opt.id == model_id:
                return idx // MODELS_PER_PAGE
        return 0

    async def _fetch_history(self, force_refresh: bool = True) -> list[SavedConversation]:
        list_fn = getattr(self.runner, "list_conversations", None)
        if callable(list_fn) and (force_refresh or not self._history_cache):
            self._history_cache = list(await list_fn())
        return self._history_cache

    def _build_history_keyboard(
        self,
        conversations: list[SavedConversation],
        page: int = 0,
        include_back: bool = True,
    ) -> tuple[int, int, InlineKeyboardMarkup]:
        total_pages = max(1, (len(conversations) + HISTORY_PER_PAGE - 1) // HISTORY_PER_PAGE)
        safe_page = max(0, min(page, total_pages - 1))
        start = safe_page * HISTORY_PER_PAGE
        end = start + HISTORY_PER_PAGE

        active_conv = self.state.get_conversation_id()
        rows: list[list[InlineKeyboardButton]] = []
        for idx in range(start, min(end, len(conversations))):
            conv = conversations[idx]
            label = format_history_button_label(conv, is_active=(conv.id == active_conv))
            rows.append([InlineKeyboardButton(label, callback_data=f"hsel:{idx}")])

        if total_pages > 1:
            prev_p = (safe_page - 1) % total_pages
            next_p = (safe_page + 1) % total_pages
            rows.append(
                [
                    InlineKeyboardButton("◀️ Ant.", callback_data=f"hpage:{prev_p}"),
                    InlineKeyboardButton(
                        f"{safe_page + 1}/{total_pages}", callback_data=f"hpage:{safe_page}"
                    ),
                    InlineKeyboardButton("Sig. ▶️", callback_data=f"hpage:{next_p}"),
                ]
            )

        bottom: list[InlineKeyboardButton] = [
            InlineKeyboardButton("🆕 Nuevo hilo", callback_data="new_conv"),
            InlineKeyboardButton("🔄 Recargar", callback_data="hrefresh"),
        ]
        if include_back:
            bottom.insert(0, InlineKeyboardButton("⬅️ Panel", callback_data="menu_home"))
        rows.append(bottom)
        return safe_page, total_pages, InlineKeyboardMarkup(rows)

    async def _build_usage_html(self) -> str:
        usage_fn = getattr(self.runner, "get_usage", None)
        quotas: list[QuotaEntry] = await usage_fn() if callable(usage_fn) else []
        disk_target = self.state.active_project or self.config.projects_root
        ram_used, ram_total, disk_free = await asyncio.to_thread(
            _get_pc_stats, disk_target
        )
        return format_usage_html(
            quotas=quotas,
            ram_used_gb=ram_used,
            ram_total_gb=ram_total,
            disk_free_gb=disk_free,
        )

    def _format_status_html(self) -> str:
        proj = self.state.active_project
        conv = self.state.get_conversation_id(proj) if proj is not None else None
        return format_panel_html(
            project_name=proj.name if proj is not None else None,
            project_path=proj,
            mode=self.state.mode,
            conv_id=conv,
            is_busy=self._is_busy,
            model_label=self._resolve_model_label(self.state.model),
        )

    async def _require_active_project(self, msg: Any, query: Any = None) -> Path | None:
        proj = self.state.active_project
        if proj is not None:
            return proj
        candidates, kb = self._build_projects_keyboard(include_back=True)
        prompt_html = (
            "📁 <b>Ningún proyecto seleccionado</b>\n\n"
            "Elige primero una carpeta en la lista de abajo para empezar a trabajar:"
            if candidates
            else format_projects_menu_html(None, has_candidates=False)
        )
        if query is not None:
            await _safe_query_edit_html(query, prompt_html, reply_markup=kb)
        elif msg is not None:
            await self._send_html_safe(msg, prompt_html, reply_markup=kb)
        return None

    async def _call_with_retry(
        self,
        factory: Callable[[], Awaitable[Any]],
        attempts: int = 3,
    ) -> Any:
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                return await factory()
            except RetryAfter as exc:
                last_exc = exc
                if attempt + 1 >= attempts:
                    raise
                await asyncio.sleep(float(exc.retry_after) + 0.5)
            except (TimedOut, NetworkError) as exc:
                last_exc = exc
                if attempt + 1 >= attempts:
                    raise
                delay = self._retry_base_delay * (2**attempt)
                logger.warning(
                    "Reintento Telegram (%d/%d) tras error de red (%s)...",
                    attempt + 1,
                    attempts,
                    exc,
                )
                await asyncio.sleep(delay)
        assert last_exc is not None
        raise last_exc

    async def _send_text(
        self,
        msg: Any,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        parse_mode: str | None = None,
    ) -> Any:
        sent = await self._call_with_retry(
            lambda: msg.reply_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        )
        mid = getattr(sent, "message_id", None)
        if isinstance(mid, int):
            self.state.record_message_ids([mid])
        return sent

    async def _send_html_safe(
        self,
        message: Any,
        html_text: str,
        plain_fallback: str | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Any:
        try:
            return await self._send_text(
                message,
                html_text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        except BadRequest:
            fallback = plain_fallback if plain_fallback is not None else strip_html_tags(html_text)
            return await self._send_text(message, fallback, reply_markup=reply_markup)

    async def handle_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        if msg:
            await self._send_html_safe(
                msg, self._format_status_html(), reply_markup=_main_menu_keyboard()
            )

    async def handle_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        proj = await self._require_active_project(msg)
        if proj is None:
            return
        self.state.clear_conversation(proj)
        if msg:
            await self._send_html_safe(
                msg,
                f"🆕 <b>Conversación reiniciada</b> en <code>{html.escape(proj.name)}</code>.\n"
                "<i>El próximo mensaje abrirá un hilo limpio.</i>",
                reply_markup=_main_menu_keyboard(),
            )

    async def handle_clear(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        if not msg:
            return
        await self._perform_clear(msg, getattr(context, "bot", None))

    async def _perform_clear(self, msg: Any, bot: Any) -> None:
        chat_id = getattr(msg, "chat_id", None) or getattr(getattr(msg, "chat", None), "id", None)
        current_mid = getattr(msg, "message_id", None)

        candidates: set[int] = set(self.state.pop_tracked_message_ids())
        if isinstance(current_mid, int) and current_mid > 0:
            start_id = max(1, current_mid - 150)
            candidates.update(range(start_id, current_mid + 1))

        if bot is not None and chat_id is not None and candidates:
            ordered = sorted(candidates, reverse=True)
            for i in range(0, len(ordered), 100):
                batch = ordered[i : i + 100]
                try:
                    await bot.delete_messages(chat_id=chat_id, message_ids=batch)
                except TelegramError:
                    for single_id in batch:
                        try:
                            await bot.delete_message(chat_id=chat_id, message_id=single_id)
                        except TelegramError:
                            pass

        self.state.clear_conversation()
        proj = self.state.active_project
        clear_notice = (
            f"🧹 <b>Chat limpiado</b> y conversación reiniciada en <code>{html.escape(proj.name)}</code>."
            if proj is not None
            else "🧹 <b>Chat limpiado.</b> Selecciona un proyecto en <b>📁 Proyectos</b> cuando quieras empezar."
        )
        await self._send_html_safe(
            msg,
            clear_notice,
            reply_markup=_main_menu_keyboard(),
        )

    async def handle_mode(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        if msg:
            await self._send_html_safe(
                msg,
                format_mode_menu_html(self.state.mode),
                reply_markup=_mode_keyboard(
                    self.state.mode,
                    include_back=True,
                    allow_yolo=self.config.allow_yolo_mode,
                ),
            )

    async def handle_model(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        if not msg:
            return

        models = await self._ensure_models()
        args = getattr(context, "args", None) or []
        if args:
            query_str = " ".join(args).strip()
            low = query_str.lower()
            if low in {"auto", "default", "reset", "none", "defecto"}:
                self.state.set_model(None)
                await self._send_html_safe(
                    msg,
                    "✅ <b>Modelo restablecido a:</b> Automático (por defecto)",
                    reply_markup=_main_menu_keyboard(),
                )
                return

            matched: ModelOption | None = None
            for opt in models:
                if opt.id.lower() == low or opt.label.lower() == low:
                    matched = opt
                    break
            if matched is None:
                for opt in models:
                    if low in opt.id.lower() or low in opt.label.lower():
                        matched = opt
                        break

            if matched is None:
                await self._send_html_safe(
                    msg,
                    f"⚠️ El modelo <code>{html.escape(query_str)}</code> no figura en la lista oficial disponible.\n"
                    "Usa <code>/model</code> para elegir uno válido.",
                )
                return

            self.state.set_model(matched.id)
            await self._send_html_safe(
                msg,
                f"✅ <b>Modelo seleccionado:</b> {html.escape(matched.label)} (<code>{html.escape(matched.id)}</code>)",
                reply_markup=_main_menu_keyboard(),
            )
            return

        start_page = self._find_model_page(models, self.state.model)
        safe_page, total_pages, kb = self._build_models_keyboard(
            models, page=start_page, include_back=True
        )
        current_label = self._resolve_model_label(self.state.model) or "Automático (por defecto)"
        await self._send_html_safe(
            msg,
            format_model_menu_html(current_label, self.state.model, safe_page, total_pages),
            reply_markup=kb,
        )

    async def handle_history(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        if not msg:
            return

        convs = await self._fetch_history(force_refresh=True)
        args = getattr(context, "args", None) or []
        if args:
            proj = await self._require_active_project(msg)
            if proj is None:
                return
            prefix = args[0].strip().lower()
            matched = next((c for c in convs if c.id.lower().startswith(prefix)), None)
            if matched is None:
                await self._send_html_safe(
                    msg,
                    f"⚠️ No se encontró ninguna conversación con ID que empiece por <code>{html.escape(prefix)}</code>.",
                )
                return
            self.state.set_conversation_id(matched.id, project=proj)
            await self._send_html_safe(
                msg,
                f"✅ <b>Conversación retomada:</b> {html.escape(matched.title)}\n"
                f"🆔 <code>{html.escape(matched.id)}</code>\n\n"
                "<i>Envía tu siguiente mensaje para continuar este hilo.</i>",
                reply_markup=_main_menu_keyboard(),
            )
            return

        proj_label = self.state.active_project.name if self.state.active_project else "Ninguno seleccionado"
        safe_page, _, kb = self._build_history_keyboard(convs, page=0, include_back=True)
        await self._send_html_safe(
            msg,
            format_history_menu_html(
                proj_label,
                self.state.get_conversation_id(),
                convs,
                page=safe_page,
                page_size=HISTORY_PER_PAGE,
            ),
            reply_markup=kb,
        )

    async def handle_usage(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        if not msg:
            return
        rendered = await self._build_usage_html()
        await self._send_html_safe(msg, rendered, reply_markup=_usage_keyboard(include_back=True))

    def _build_projects_keyboard(
        self, include_back: bool = True
    ) -> tuple[list[Path], InlineKeyboardMarkup]:
        candidates = self.state.list_candidate_projects(self.config.projects_root)
        active = self.state.active_project
        rows: list[list[InlineKeyboardButton]] = []
        for idx, folder in enumerate(candidates):
            is_active = active is not None and folder.resolve() == active.resolve()
            prefix = "✅ " if is_active else "📁 "
            rows.append([InlineKeyboardButton(f"{prefix}{folder.name}", callback_data=f"proj:{idx}")])
        if include_back:
            rows.append([InlineKeyboardButton("⬅️ Volver al panel", callback_data="menu_home")])
        return candidates, InlineKeyboardMarkup(rows)

    async def handle_projects(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        if not msg:
            return

        args = getattr(context, "args", None) or []
        if args:
            raw_path = " ".join(args).strip().strip('"')
            try:
                target = Path(raw_path)
                if not target.is_absolute():
                    target = (self.config.projects_root / target).resolve()
                self.state.set_active_project(target)
            except (ValueError, OSError) as exc:
                await self._send_html_safe(
                    msg,
                    f"⚠️ La ruta no es una carpeta válida: <code>{html.escape(raw_path)}</code> ({html.escape(str(exc))})",
                )
                return
            assert self.state.active_project is not None
            await self._send_html_safe(
                msg,
                f"✅ <b>Proyecto cambiado a:</b> <code>{html.escape(self.state.active_project.name)}</code>\n"
                f"📍 <code>{html.escape(str(self.state.active_project))}</code>",
                reply_markup=_main_menu_keyboard(),
            )
            return

        candidates, kb = self._build_projects_keyboard(include_back=True)
        await self._send_html_safe(
            msg,
            format_projects_menu_html(self.state.active_project, has_candidates=bool(candidates)),
            reply_markup=kb,
        )

    async def handle_diff(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        if not msg:
            return
        workspace = await self._require_active_project(msg)
        if workspace is None:
            return
        await self._send_git_summary(msg, workspace=workspace, always_reply=True)

    async def _inspect_and_cache_git(self, workspace: Path) -> GitSummary:
        summary = await asyncio.to_thread(inspect_git_changes, workspace)
        self._last_git_summary[workspace.resolve()] = summary
        return summary

    async def _send_git_summary(
        self,
        msg: Any,
        workspace: Path,
        always_reply: bool = False,
        summary: GitSummary | None = None,
    ) -> bool:
        if summary is None:
            summary = await self._inspect_and_cache_git(workspace)
        else:
            self._last_git_summary[workspace.resolve()] = summary

        if not summary.is_repo:
            if always_reply:
                await self._send_html_safe(
                    msg,
                    f"ℹ️ La carpeta <code>{html.escape(workspace.name)}</code> no es un repositorio Git.",
                )
            return False

        if not summary.has_changes:
            if always_reply:
                await self._send_html_safe(
                    msg,
                    f"✨ Sin cambios pendientes en <code>{html.escape(workspace.name)}</code>.",
                )
            return False

        card_html = format_git_summary_html(workspace.name, summary)
        kb = _git_summary_keyboard(summary)
        await self._send_html_safe(msg, card_html, reply_markup=kb)
        return True

    async def handle_screenshot(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        if not msg:
            return

        if not self.config.enable_screenshots:
            await self._send_html_safe(
                msg,
                "🔒 Las capturas de pantalla están desactivadas por seguridad (<code>ENABLE_SCREENSHOTS=false</code>).",
            )
            return

        shot_name = f"screen_{uuid.uuid4().hex[:10]}.jpg"
        try:
            data_bytes = await asyncio.to_thread(capture_screen_bytes)
            try:
                sent = await self._call_with_retry(
                    lambda: msg.reply_photo(
                        photo=io.BytesIO(data_bytes),
                        caption="🖥 Captura actual de tu PC",
                    )
                )
            except BadRequest:
                sent = await self._call_with_retry(
                    lambda: msg.reply_document(
                        document=io.BytesIO(data_bytes),
                        filename=shot_name,
                        caption="🖥 Captura actual de tu PC",
                    )
                )
            mid = getattr(sent, "message_id", None)
            if isinstance(mid, int):
                self.state.record_message_ids([mid])
        except Exception as exc:
            await self._send_html_safe(
                msg,
                f"⚠️ No se pudo capturar la pantalla (<code>{html.escape(str(exc))}</code>).\n"
                "<i>Asegúrate de haber iniciado el bot directamente desde Windows con start_bot.bat.</i>",
            )

    async def handle_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        cancelled = await self.runner.cancel()
        if msg:
            if cancelled:
                await self._send_html_safe(msg, "⏹ <b>Deteniendo la tarea en curso…</b>")
            else:
                await self._send_html_safe(msg, "ℹ️ No hay ninguna tarea ejecutándose ahora mismo.")

    async def handle_prompt(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        if not msg or not msg.text:
            return
        prompt = msg.text.strip()
        if not prompt:
            return
        await self._execute_prompt(msg, prompt, mode=self.state.mode)

    async def handle_attachment(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        msg = update.effective_message
        if not msg:
            return

        if self._is_busy:
            await self._send_html_safe(
                msg,
                "⚠️ <b>Ya hay una tarea en ejecución</b> en este momento.\n"
                "Espera a que acabe o detenla primero.",
                reply_markup=_stop_keyboard(),
            )
            return

        max_bytes = self.config.max_attachment_mb * 1024 * 1024
        doc_obj = getattr(msg, "document", None)
        photos_obj = getattr(msg, "photo", None)

        if doc_obj is not None:
            fsize = getattr(doc_obj, "file_size", None)
            if isinstance(fsize, int) and fsize > max_bytes:
                await self._send_html_safe(
                    msg,
                    f"⚠️ El archivo supera el tamaño máximo permitido ({self.config.max_attachment_mb} MB).",
                )
                return
        elif photos_obj:
            fsize = getattr(photos_obj[-1], "file_size", None)
            if isinstance(fsize, int) and fsize > max_bytes:
                await self._send_html_safe(
                    msg,
                    f"⚠️ La imagen supera el tamaño máximo permitido ({self.config.max_attachment_mb} MB).",
                )
                return

        active_workspace = await self._require_active_project(msg)
        if active_workspace is None:
            return

        inbox_dir = active_workspace / ".antigravity_inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        inbox_gitignore = inbox_dir / ".gitignore"
        if not inbox_gitignore.exists():
            try:
                inbox_gitignore.write_text("*\n!.gitignore\n", encoding="utf-8")
            except OSError:
                pass

        # Purge stale inbox files older than 24 hours
        cutoff = time.time() - 86400
        try:
            for item in inbox_dir.iterdir():
                if item.name != ".gitignore" and item.is_file():
                    if item.stat().st_mtime < cutoff:
                        item.unlink(missing_ok=True)
        except OSError:
            pass

        unique_prefix = f"{int(time.time())}_{uuid.uuid4().hex[:6]}"

        saved_path: Path | None = None
        try:
            if getattr(msg, "document", None) is not None:
                doc = msg.document
                fname = _safe_filename(getattr(doc, "file_name", None) or "adjunto")
                saved_path = inbox_dir / f"{unique_prefix}_{fname}"
                tg_file = await doc.get_file()
                await tg_file.download_to_drive(custom_path=saved_path)
            elif getattr(msg, "photo", None):
                photo = msg.photo[-1]
                saved_path = inbox_dir / f"{unique_prefix}_photo.jpg"
                tg_file = await photo.get_file()
                await tg_file.download_to_drive(custom_path=saved_path)
        except Exception as exc:
            await self._send_html_safe(
                msg, f"⚠️ Error al descargar el archivo adjunto: <code>{html.escape(str(exc))}</code>"
            )
            return

        if saved_path is None:
            return

        user_caption = (getattr(msg, "caption", None) or "").strip()
        instruction = user_caption or "Revisa y analiza este archivo adjunto."
        combined_prompt = (
            f"{instruction}\n\n"
            f"[Archivo adjunto guardado localmente en: {saved_path}]"
        )
        await self._execute_prompt(msg, combined_prompt, mode=self.state.mode)

    async def _execute_prompt(
        self,
        msg: Any,
        prompt: str,
        mode: ExecutionMode,
    ) -> None:
        if self._is_busy:
            await self._send_html_safe(
                msg,
                "⚠️ <b>Ya hay una tarea en ejecución</b> en este momento.\n"
                "Espera a que acabe o detenla primero.",
                reply_markup=_stop_keyboard(),
            )
            return

        if await self._require_active_project(msg) is None:
            return

        if mode == "yolo" and not self.config.allow_yolo_mode:
            self.state.set_mode("auto")
            mode = "auto"

        async with self._prompt_gate:
            try:
                return await self._execute_prompt_locked(msg, prompt, mode)
            finally:
                if mode == "yolo" and self.state.mode == "yolo":
                    self.state.set_mode("auto")

    async def _execute_prompt_locked(
        self,
        msg: Any,
        prompt: str,
        mode: ExecutionMode,
    ) -> None:
        workspace = self.state.active_project
        if workspace is None:
            await self._require_active_project(msg)
            return
        epoch = self.state.get_epoch(workspace)
        conv_id = self.state.get_conversation_id(workspace)
        started_at = time.monotonic()
        throttler = ProgressThrottler(min_interval_sec=2.0)

        active_model_id = self.state.model
        active_model_label = self._resolve_model_label(active_model_id)

        initial_html = format_progress_message(
            project_name=workspace.name,
            mode=mode,
            steps=[],
            elapsed_sec=0.0,
            model_label=active_model_label,
        )
        progress_msg: Any = None
        try:
            progress_msg = await self._send_html_safe(
                msg, initial_html, reply_markup=_stop_keyboard()
            )
        except (TimedOut, NetworkError) as exc:
            logger.warning(
                "No se pudo enviar banner inicial por timeout de red (%s); ejecutando tarea igualmente.",
                exc,
            )

        async def on_progress(steps: list[str], partial_text: str) -> None:
            if progress_msg is None:
                return
            elapsed = time.monotonic() - started_at
            rendered = format_progress_message(
                project_name=workspace.name,
                mode=mode,
                steps=steps,
                elapsed_sec=elapsed,
                partial_text=partial_text,
                model_label=active_model_label,
            )
            if not throttler.should_send(rendered):
                return
            try:
                await progress_msg.edit_text(
                    rendered, reply_markup=_stop_keyboard(), parse_mode=ParseMode.HTML
                )
            except RetryAfter as exc:
                throttler.min_interval_sec = max(
                    throttler.min_interval_sec, float(exc.retry_after) + 0.5
                )
            except TelegramError:
                pass

        try:
            result = await self.runner.run_turn(
                prompt=prompt,
                workspace=workspace,
                mode=mode,
                conversation_id=conv_id,
                model=active_model_id,
                on_progress=on_progress,
            )
        except AgyBusyError:
            await _safe_edit_html(
                progress_msg,
                "⚠️ <b>Ya hay una tarea en ejecución</b> en este momento.",
                reply_markup=_stop_keyboard(),
            )
            return
        except FileNotFoundError:
            err_html = (
                f"❌ No se encontró <code>agy.exe</code> en: <code>{html.escape(str(self.config.agy_bin))}</code>\n"
                "Revisa <code>AGY_BIN_PATH</code> en tu archivo <code>.env</code>."
            )
            if progress_msg is not None:
                await _safe_edit_html(progress_msg, err_html)
            else:
                await self._send_html_safe(msg, err_html)
            return
        except Exception as exc:
            err_html = f"❌ Error inesperado al ejecutar Antigravity:\n<pre>{html.escape(str(exc))}</pre>"
            if progress_msg is not None:
                await _safe_edit_html(progress_msg, err_html)
            else:
                await self._send_html_safe(msg, err_html)
            return

        elapsed_total = time.monotonic() - started_at
        if result.conversation_id:
            self.state.set_conversation_id(
                result.conversation_id,
                project=workspace,
                expected_epoch=epoch,
            )

        if result.cancelled:
            await _safe_edit_html(
                progress_msg,
                format_completion_header_html(
                    workspace.name, elapsed_total, result.steps, status="cancelled"
                ),
            )
            return

        if result.timed_out:
            await _safe_edit_html(
                progress_msg,
                format_completion_header_html(
                    workspace.name,
                    elapsed_total,
                    result.steps,
                    status="timeout",
                    detail=f"Límite configurado: {self.config.task_timeout_sec}s",
                ),
            )
        elif result.return_code != 0 and not result.text:
            err_preview = result.error_output[:1500] or "Sin salida de error detallada."
            await _safe_edit_html(
                progress_msg,
                format_completion_header_html(
                    workspace.name,
                    elapsed_total,
                    result.steps,
                    status="error",
                    detail=f"Código {result.return_code}\n{err_preview}",
                ),
            )
            return
        else:
            await _safe_edit_html(
                progress_msg,
                format_completion_header_html(
                    workspace.name, elapsed_total, result.steps, status="ok"
                ),
            )

        body = result.text.strip() or "(Tarea completada sin respuesta de texto adicional)."

        git_summary: GitSummary | None = None
        has_git_card = False
        if mode != "plan":
            git_summary = await self._inspect_and_cache_git(workspace)
            has_git_card = bool(git_summary.is_repo and git_summary.has_changes)

        action_kb: InlineKeyboardMarkup | None = None
        if mode == "plan" and not result.timed_out and result.return_code == 0:
            if (
                self.state.active_project is not None
                and workspace.resolve() == self.state.active_project.resolve()
            ):
                self.state.set_last_plan_prompt(prompt)
            action_kb = _plan_actions_keyboard()
        elif not has_git_card:
            action_kb = _quick_response_keyboard()

        if len(body) > 16000:
            preview_chunk = format_response_chunks(body, limit=3400)[0]
            await self._send_html_safe(
                msg,
                preview_chunk + "\n\n📎 <i>Respuesta larga adjuntada completa abajo</i>",
                reply_markup=action_kb,
            )
            payload_bytes = body.encode("utf-8")
            sent_doc = await self._call_with_retry(
                lambda: msg.reply_document(
                    document=io.BytesIO(payload_bytes),
                    filename="respuesta_antigravity.md",
                )
            )
            doc_mid = getattr(sent_doc, "message_id", None)
            if isinstance(doc_mid, int):
                self.state.record_message_ids([doc_mid])
        else:
            chunks = format_response_chunks(body, limit=3800)
            for idx, chunk in enumerate(chunks):
                kb = action_kb if idx == len(chunks) - 1 else None
                await self._send_html_safe(msg, chunk, reply_markup=kb)

        if has_git_card and git_summary is not None:
            await self._send_git_summary(
                msg, workspace=workspace, always_reply=False, summary=git_summary
            )

    async def handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorize(update):
            return
        query = update.callback_query
        if not query or not query.data:
            return
        await query.answer()

        data = query.data
        msg = query.message

        if data == "stop_run":
            cancelled = await self.runner.cancel()
            if msg:
                await self._send_html_safe(
                    msg,
                    "⏹ <b>Deteniendo tarea…</b>"
                    if cancelled
                    else "ℹ️ Ya no hay tarea en ejecución.",
                )
            return

        if data == "menu_home":
            await _safe_query_edit_html(
                query, self._format_status_html(), reply_markup=_main_menu_keyboard()
            )
            return

        if data == "open_panel":
            if msg:
                await self._send_html_safe(
                    msg, self._format_status_html(), reply_markup=_main_menu_keyboard()
                )
            return

        if data == "menu_projects":
            candidates, kb = self._build_projects_keyboard(include_back=True)
            await _safe_query_edit_html(
                query,
                format_projects_menu_html(
                    self.state.active_project, has_candidates=bool(candidates)
                ),
                reply_markup=kb,
            )
            return

        if data == "menu_modes":
            await _safe_query_edit_html(
                query,
                format_mode_menu_html(self.state.mode),
                reply_markup=_mode_keyboard(
                    self.state.mode,
                    include_back=True,
                    allow_yolo=self.config.allow_yolo_mode,
                ),
            )
            return

        if data in ("menu_models", "mrefresh"):
            models = await self._ensure_models(force_refresh=(data == "mrefresh"))
            page = self._find_model_page(models, self.state.model)
            safe_page, total_pages, kb = self._build_models_keyboard(
                models, page=page, include_back=True
            )
            current_label = self._resolve_model_label(self.state.model) or "Automático (por defecto)"
            await _safe_query_edit_html(
                query,
                format_model_menu_html(current_label, self.state.model, safe_page, total_pages),
                reply_markup=kb,
            )
            return

        if data.startswith("mpage:"):
            models = await self._ensure_models()
            try:
                req_page = int(data.split(":", 1)[1])
            except ValueError:
                req_page = 0
            safe_page, total_pages, kb = self._build_models_keyboard(
                models, page=req_page, include_back=True
            )
            current_label = self._resolve_model_label(self.state.model) or "Automático (por defecto)"
            await _safe_query_edit_html(
                query,
                format_model_menu_html(current_label, self.state.model, safe_page, total_pages),
                reply_markup=kb,
            )
            return

        if data == "mreset":
            self.state.set_model(None)
            models = await self._ensure_models()
            safe_page, total_pages, kb = self._build_models_keyboard(
                models, page=0, include_back=True
            )
            await _safe_query_edit_html(
                query,
                format_model_menu_html("Automático (por defecto)", None, safe_page, total_pages),
                reply_markup=kb,
            )
            return

        if data.startswith("msel:"):
            models = await self._ensure_models()
            try:
                idx = int(data.split(":", 1)[1])
                chosen_opt = models[idx]
            except (ValueError, IndexError):
                return
            self.state.set_model(chosen_opt.id)
            page = idx // MODELS_PER_PAGE
            safe_page, total_pages, kb = self._build_models_keyboard(
                models, page=page, include_back=True
            )
            await _safe_query_edit_html(
                query,
                format_model_menu_html(chosen_opt.label, chosen_opt.id, safe_page, total_pages),
                reply_markup=kb,
            )
            return

        if data in ("menu_history", "hrefresh"):
            convs = await self._fetch_history(force_refresh=True)
            proj_label = (
                self.state.active_project.name
                if self.state.active_project is not None
                else "Ninguno seleccionado"
            )
            safe_page, _, kb = self._build_history_keyboard(convs, page=0, include_back=True)
            await _safe_query_edit_html(
                query,
                format_history_menu_html(
                    proj_label,
                    self.state.get_conversation_id(),
                    convs,
                    page=safe_page,
                    page_size=HISTORY_PER_PAGE,
                ),
                reply_markup=kb,
            )
            return

        if data.startswith("hpage:"):
            convs = await self._fetch_history(force_refresh=False)
            try:
                req_page = int(data.split(":", 1)[1])
            except ValueError:
                req_page = 0
            proj_label = (
                self.state.active_project.name
                if self.state.active_project is not None
                else "Ninguno seleccionado"
            )
            safe_page, _, kb = self._build_history_keyboard(convs, page=req_page, include_back=True)
            await _safe_query_edit_html(
                query,
                format_history_menu_html(
                    proj_label,
                    self.state.get_conversation_id(),
                    convs,
                    page=safe_page,
                    page_size=HISTORY_PER_PAGE,
                ),
                reply_markup=kb,
            )
            return

        if data.startswith("hsel:"):
            proj = await self._require_active_project(msg, query=query)
            if proj is None:
                return
            convs = await self._fetch_history(force_refresh=False)
            try:
                idx = int(data.split(":", 1)[1])
                chosen_conv = convs[idx]
            except (ValueError, IndexError):
                return
            self.state.set_conversation_id(chosen_conv.id, project=proj)
            page = idx // HISTORY_PER_PAGE
            safe_page, _, kb = self._build_history_keyboard(convs, page=page, include_back=True)
            await _safe_query_edit_html(
                query,
                f"✅ <b>Conversación retomada:</b> {html.escape(chosen_conv.title)}\n"
                f"🆔 <code>{html.escape(chosen_conv.id[:8])}</code>  •  🕒 {html.escape(chosen_conv.modified)}\n\n"
                "<i>Ya puedes escribir tu siguiente instrucción para continuar este hilo.</i>",
                reply_markup=kb,
            )
            return

        if data in ("show_usage", "refresh_usage"):
            rendered = await self._build_usage_html()
            await _safe_query_edit_html(
                query,
                rendered,
                reply_markup=_usage_keyboard(include_back=True),
            )
            return

        if data.startswith("mode:"):
            chosen = data.split(":", 1)[1]
            if chosen == "yolo" and not self.config.allow_yolo_mode:
                if msg:
                    await self._send_html_safe(
                        msg,
                        "🔒 El modo <b>🔓 Total</b> está deshabilitado por seguridad (<code>ALLOW_YOLO_MODE=false</code> en <code>.env</code>).",
                    )
                return
            if chosen in ("plan", "auto", "yolo"):
                self.state.set_mode(chosen)  # type: ignore[arg-type]
                await _safe_query_edit_html(
                    query,
                    format_mode_menu_html(chosen),
                    reply_markup=_mode_keyboard(
                        chosen,
                        include_back=True,
                        allow_yolo=self.config.allow_yolo_mode,
                    ),
                )
            return

        if data.startswith("proj:"):
            try:
                idx = int(data.split(":", 1)[1])
                candidates = self.state.list_candidate_projects(self.config.projects_root)
                selected = candidates[idx]
                self.state.set_active_project(selected)
                _, kb = self._build_projects_keyboard(include_back=True)
                await _safe_query_edit_html(
                    query,
                    f"✅ <b>Proyecto activo:</b> <code>{html.escape(selected.name)}</code>\n"
                    f"📍 <code>{html.escape(str(selected))}</code>",
                    reply_markup=kb,
                )
            except (ValueError, IndexError, OSError) as exc:
                if msg:
                    await self._send_html_safe(
                        msg, f"⚠️ No se pudo seleccionar ese proyecto: <code>{html.escape(str(exc))}</code>"
                    )
            return

        if data == "new_conv":
            proj = await self._require_active_project(msg, query=query)
            if proj is None:
                return
            self.state.clear_conversation(proj)
            if msg:
                await self._send_html_safe(
                    msg,
                    f"🆕 <b>Conversación limpia</b> en <code>{html.escape(proj.name)}</code>.",
                    reply_markup=_main_menu_keyboard(),
                )
            return

        if data == "show_diff":
            if msg:
                workspace = await self._require_active_project(msg)
                if workspace is not None:
                    await self._send_git_summary(msg, workspace=workspace, always_reply=True)
            return

        if data in ("refresh_diff", "diff_back"):
            workspace = await self._require_active_project(msg, query=query)
            if workspace is None:
                return
            if data == "refresh_diff" or workspace.resolve() not in self._last_git_summary:
                summary = await self._inspect_and_cache_git(workspace)
            else:
                summary = self._last_git_summary[workspace.resolve()]

            if not summary.is_repo:
                await _safe_query_edit_html(
                    query,
                    f"ℹ️ La carpeta <code>{html.escape(workspace.name)}</code> no es un repositorio Git.",
                    reply_markup=_main_menu_keyboard(),
                )
                return
            if not summary.has_changes:
                await _safe_query_edit_html(
                    query,
                    f"✨ Sin cambios pendientes en <code>{html.escape(workspace.name)}</code>.",
                    reply_markup=_main_menu_keyboard(),
                )
                return

            await _safe_query_edit_html(
                query,
                format_git_summary_html(workspace.name, summary),
                reply_markup=_git_summary_keyboard(summary),
            )
            return

        if data.startswith("diff_file:"):
            workspace = await self._require_active_project(msg, query=query)
            if workspace is None:
                return
            summary = self._last_git_summary.get(workspace.resolve())
            if summary is None:
                summary = await self._inspect_and_cache_git(workspace)
            try:
                idx = int(data.split(":", 1)[1])
                fc = summary.files[idx]
            except (ValueError, IndexError):
                # Re-inspect once in case files changed since card was sent
                summary = await self._inspect_and_cache_git(workspace)
                if not summary.has_changes or not summary.files:
                    await _safe_query_edit_html(
                        query,
                        f"✨ Sin cambios pendientes en <code>{html.escape(workspace.name)}</code>.",
                        reply_markup=_main_menu_keyboard(),
                    )
                    return
                idx = 0
                fc = summary.files[0]

            file_html = format_file_diff_html(
                workspace.name, fc, index=idx, total=len(summary.files)
            )
            kb = _file_diff_keyboard(
                index=idx,
                total=len(summary.files),
                has_full_diff=bool(summary.full_diff),
            )
            await _safe_query_edit_html(query, file_html, reply_markup=kb)
            return

        if data == "dl_diff":
            if msg:
                workspace = await self._require_active_project(msg)
                if workspace is None:
                    return
                summary = await self._inspect_and_cache_git(workspace)
                if summary.full_diff:
                    bio = io.BytesIO(summary.full_diff.encode("utf-8"))
                    fname = f"{workspace.name}.diff"
                    bio.name = fname
                    sent_doc = await self._call_with_retry(
                        lambda: msg.reply_document(
                            document=bio, filename=fname, caption="📄 Git diff completo"
                        )
                    )
                    doc_mid = getattr(sent_doc, "message_id", None)
                    if isinstance(doc_mid, int):
                        self.state.record_message_ids([doc_mid])
                else:
                    await self._send_html_safe(msg, "ℹ️ No hay diff disponible para descargar.")
            return

        if data == "take_screen":
            await self.handle_screenshot(update, context)
            return

        if data == "clear_chat":
            if msg:
                await self._perform_clear(msg, getattr(context, "bot", None))
            return

        if data == "exec_plan":
            if msg:
                if await self._require_active_project(msg) is None:
                    return
                conv_id = self.state.get_conversation_id()
                plan_prompt = self.state.last_plan_prompt
                if not conv_id and not plan_prompt:
                    await self._send_html_safe(
                        msg,
                        "ℹ️ No hay ningún plan activo pendiente en este proyecto (la conversación se reinició o cambió de carpeta).",
                    )
                    return
                run_prompt = (
                    EXEC_PLAN_PROMPT
                    if conv_id
                    else f"{plan_prompt}\n\n{EXEC_PLAN_PROMPT}"
                )
                await self._execute_prompt(msg, run_prompt, mode="auto")
            return
