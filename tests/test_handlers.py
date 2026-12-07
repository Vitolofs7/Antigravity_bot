from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from telegram.error import BadRequest, TimedOut

from src.agy_runner import AgyBusyError, AgyRunResult
from src.config import BotConfig
from src.handlers import BotController
from src.state import BotState


class FakeProgressMessage:
    def __init__(self, text: str, reply_markup=None) -> None:
        self.text = text
        self.reply_markup = reply_markup
        self.edits: list[str] = []

    async def edit_text(self, text: str, reply_markup=None, parse_mode=None) -> None:
        self.text = text
        self.reply_markup = reply_markup
        self.edits.append(text)


class FakeMessage:
    _next_id = 100

    def __init__(self, text: str = "", caption: str | None = None, message_id: int | None = None) -> None:
        if message_id is None:
            FakeMessage._next_id += 1
            message_id = FakeMessage._next_id
        self.message_id = message_id
        self.chat_id = 777
        self.chat = SimpleNamespace(id=777)
        self.text = text
        self.caption = caption
        self.replies: list[dict] = []
        self.documents: list[dict] = []
        self.photos: list[dict] = []
        self.fail_markdown_once = False
        self.fail_photo = False
        self.timeouts_remaining = 0
        self.photo = []
        self.document = None

    async def reply_text(self, text: str, reply_markup=None, parse_mode=None):
        if self.timeouts_remaining > 0:
            self.timeouts_remaining -= 1
            raise TimedOut("ConnectTimeout")
        if self.fail_markdown_once and parse_mode is not None:
            self.fail_markdown_once = False
            raise BadRequest("Can't parse entities: unclosed `")
        FakeMessage._next_id += 1
        sent = FakeProgressMessage(text, reply_markup=reply_markup)
        sent.message_id = FakeMessage._next_id
        self.replies.append({"text": text, "reply_markup": reply_markup, "parse_mode": parse_mode, "message_id": sent.message_id})
        return sent

    async def reply_document(self, document, filename: str | None = None, caption: str | None = None):
        FakeMessage._next_id += 1
        out = SimpleNamespace(message_id=FakeMessage._next_id)
        self.documents.append({"document": document, "filename": filename, "caption": caption})
        return out

    async def reply_photo(self, photo, caption: str | None = None):
        if self.fail_photo:
            raise BadRequest("Photo_invalid_dimensions")
        FakeMessage._next_id += 1
        out = SimpleNamespace(message_id=FakeMessage._next_id)
        self.photos.append({"photo": photo, "caption": caption})
        return out


def make_update(user_id: int, text: str = "", callback_data: str | None = None):
    msg = FakeMessage(text=text)
    user = SimpleNamespace(id=user_id, username="owner")
    callback_query = None
    if callback_data is not None:
        callback_query = SimpleNamespace(
            data=callback_data,
            message=msg,
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
    return SimpleNamespace(
        effective_user=user,
        effective_message=msg,
        message=msg if callback_data is None else None,
        callback_query=callback_query,
    )


def build_fixture(tmp_path: Path, allowed_user_id: int | None = 777):
    proj_root = tmp_path / "projects"
    proj_root.mkdir()
    proj_a = proj_root / "app_uno"
    proj_b = proj_root / "app_dos"
    proj_a.mkdir()
    proj_b.mkdir()

    cfg = BotConfig(
        bot_token="123:TOKEN",
        allowed_user_id=allowed_user_id,
        agy_bin=tmp_path / "agy.exe",
        projects_root=proj_root,
        app_data_dir=None,
        task_timeout_sec=60,
        state_file=tmp_path / "state.json",
    )
    state = BotState.load(cfg.state_file, default_project=proj_a)

    fake_runner = SimpleNamespace(
        is_running=False,
        run_turn=AsyncMock(),
        cancel=AsyncMock(return_value=True),
    )
    controller = BotController(config=cfg, state=state, runner=fake_runner)
    return controller, state, fake_runner, proj_a, proj_b


async def test_unauthorized_user_is_ignored_completely(tmp_path: Path):
    controller, _, fake_runner, _, _ = build_fixture(tmp_path, allowed_user_id=777)
    upd = make_update(user_id=999, text="Borra todo")
    ctx = SimpleNamespace(args=[])

    await controller.handle_prompt(upd, ctx)

    assert upd.effective_message.replies == []
    fake_runner.run_turn.assert_not_awaited()


async def test_bootstrap_mode_logs_locally_without_replying_on_telegram(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    controller, _, fake_runner, _, _ = build_fixture(tmp_path, allowed_user_id=None)
    upd = make_update(user_id=555123, text="Hola")
    ctx = SimpleNamespace(args=[])

    with caplog.at_level("WARNING"):
        await controller.handle_prompt(upd, ctx)

    assert upd.effective_message.replies == []
    assert "555123" in caplog.text
    fake_runner.run_turn.assert_not_awaited()


async def test_prompt_execution_saves_conversation_and_falls_back_on_broken_markdown(tmp_path: Path):
    controller, state, fake_runner, proj_a, _ = build_fixture(tmp_path, allowed_user_id=777)

    async def fake_run_turn(**kwargs):
        on_prog = kwargs.get("on_progress")
        if on_prog:
            await on_prog(["📖 read_file: main.py"], "Leyendo...")
        return AgyRunResult(
            text="Aquí tienes `código sin cerrar",
            conversation_id="conv-new-88",
            steps=["📖 read_file: main.py", "✏️ edit_file: main.py"],
            return_code=0,
        )

    fake_runner.run_turn.side_effect = fake_run_turn
    upd = make_update(user_id=777, text="Arregla main.py")
    # Simulate Telegram rejecting broken Markdown on the final reply so fallback to plain text triggers
    # First reply_text is progress message (plain text), second is final response (tries Markdown -> falls back)
    upd.effective_message.fail_markdown_once = True

    await controller.handle_prompt(upd, SimpleNamespace(args=[]))

    assert state.get_conversation_id() == "conv-new-88"
    texts = [r["text"] for r in upd.effective_message.replies]
    assert any("Aquí tienes `código sin cerrar" in t for t in texts)


async def test_plan_mode_offers_execute_button_and_runs_auto_on_same_conversation(tmp_path: Path):
    controller, state, fake_runner, _, _ = build_fixture(tmp_path, allowed_user_id=777)
    state.set_mode("plan")

    fake_runner.run_turn.return_value = AgyRunResult(
        text="Plan propuesto: 1. Crear archivo 2. Probar",
        conversation_id="conv-plan-1",
        steps=["📖 read_file: README.md"],
        return_code=0,
    )

    upd = make_update(user_id=777, text="Diseña login")
    await controller.handle_prompt(upd, SimpleNamespace(args=[]))

    # Last message should include inline keyboard with exec_plan callback
    last_reply = upd.effective_message.replies[-1]
    assert last_reply["reply_markup"] is not None
    buttons = [btn.callback_data for row in last_reply["reply_markup"].inline_keyboard for btn in row]
    assert "exec_plan" in buttons

    # Now tap [▶️ Ejecutar Plan]
    fake_runner.run_turn.return_value = AgyRunResult(
        text="Implementación completada.",
        conversation_id="conv-plan-1",
        steps=["✏️ write_file: login.py"],
        return_code=0,
    )
    cb_upd = make_update(user_id=777, callback_data="exec_plan")
    await controller.handle_callback(cb_upd, SimpleNamespace(args=[]))

    # Verify second call ran in 'auto' mode resuming 'conv-plan-1'
    second_call = fake_runner.run_turn.call_args_list[1].kwargs
    assert second_call["mode"] == "auto"
    assert second_call["conversation_id"] == "conv-plan-1"


async def test_project_switching_via_callback_and_invalid_path_guard(tmp_path: Path):
    controller, state, _, _, proj_b = build_fixture(tmp_path, allowed_user_id=777)

    # /project with invalid path warns cleanly without crashing
    bad_upd = make_update(user_id=777, text="/project Z:\\no_existe_12345")
    await controller.handle_projects(bad_upd, SimpleNamespace(args=["Z:\\no_existe_12345"]))
    assert "no es una carpeta válida" in bad_upd.effective_message.replies[-1]["text"].lower()

    # /projects lists candidate buttons and callback switches active_project
    list_upd = make_update(user_id=777, text="/projects")
    await controller.handle_projects(list_upd, SimpleNamespace(args=[]))
    kb = list_upd.effective_message.replies[-1]["reply_markup"].inline_keyboard
    proj_callbacks = [b.callback_data for row in kb for b in row if b.callback_data.startswith("proj:")]
    assert len(proj_callbacks) >= 2

    # Select proj_b
    idx_b = state.list_candidate_projects(controller.config.projects_root).index(proj_b.resolve())
    cb_upd = make_update(user_id=777, callback_data=f"proj:{idx_b}")
    await controller.handle_callback(cb_upd, SimpleNamespace(args=[]))
    assert state.active_project == proj_b.resolve()


async def test_no_project_selected_by_default_lists_only_subfolders_and_prompts_selection(tmp_path: Path):
    proyectos = tmp_path / "Proyectos"
    wikidev = proyectos / "wikidev"
    antigravity_bot = proyectos / "antigravity_bot"
    wikidev.mkdir(parents=True)
    antigravity_bot.mkdir(parents=True)

    cfg = BotConfig(
        bot_token="123:TOKEN",
        allowed_user_id=777,
        agy_bin=tmp_path / "agy.exe",
        projects_root=proyectos,
        app_data_dir=None,
        task_timeout_sec=60,
        state_file=tmp_path / "state.json",
    )
    state = BotState.load(cfg.state_file, default_project=None, allowed_root=proyectos)
    fake_runner = SimpleNamespace(is_running=False, run_turn=AsyncMock(), cancel=AsyncMock())
    controller = BotController(config=cfg, state=state, runner=fake_runner)

    # 1. Default active_project is None
    assert state.active_project is None

    # 2. /projects lists ONLY wikidev and antigravity_bot (none selected, Proyectos excluded)
    upd_projs = make_update(user_id=777, text="/projects")
    await controller.handle_projects(upd_projs, SimpleNamespace(args=[]))
    reply = upd_projs.effective_message.replies[-1]
    assert "Ninguno seleccionado" in reply["text"]
    btn_labels = [b.text for row in reply["reply_markup"].inline_keyboard for b in row]
    assert "📁 antigravity_bot" in btn_labels
    assert "📁 wikidev" in btn_labels
    assert not any("Proyectos" in lbl for lbl in btn_labels)

    # 3. Sending a prompt before picking a project asks to select one and does not run agy.exe
    upd_prompt = make_update(user_id=777, text="Analiza esto")
    await controller.handle_prompt(upd_prompt, SimpleNamespace(args=[]))
    fake_runner.run_turn.assert_not_awaited()
    assert "Ningún proyecto seleccionado" in upd_prompt.effective_message.replies[-1]["text"]


async def test_busy_guard_and_stop_command(tmp_path: Path):
    controller, _, fake_runner, _, _ = build_fixture(tmp_path, allowed_user_id=777)
    fake_runner.is_running = True
    fake_runner.run_turn.side_effect = AgyBusyError("busy")

    upd = make_update(user_id=777, text="Otra tarea")
    await controller.handle_prompt(upd, SimpleNamespace(args=[]))
    assert "en ejecución" in upd.effective_message.replies[-1]["text"].lower()

    stop_upd = make_update(user_id=777, text="/stop")
    await controller.handle_stop(stop_upd, SimpleNamespace(args=[]))
    fake_runner.cancel.assert_awaited_once()


async def test_attachment_downloads_into_project_inbox_and_passes_path_to_agy(tmp_path: Path):
    controller, _, fake_runner, proj_a, _ = build_fixture(tmp_path, allowed_user_id=777)
    fake_runner.run_turn.return_value = AgyRunResult(
        text="Imagen revisada.",
        conversation_id="conv-img-1",
        steps=[],
        return_code=0,
    )

    async def fake_download_to_drive(custom_path: Path):
        Path(custom_path).write_bytes(b"PNGDATA")

    tg_file = SimpleNamespace(download_to_drive=fake_download_to_drive)
    doc = SimpleNamespace(
        file_name="error_ui.png",
        get_file=AsyncMock(return_value=tg_file),
    )

    upd = make_update(user_id=777)
    upd.effective_message.caption = "Mira este fallo en la interfaz"
    upd.effective_message.document = doc
    upd.message = upd.effective_message

    await controller.handle_attachment(upd, SimpleNamespace(args=[]))

    call_kwargs = fake_runner.run_turn.call_args.kwargs
    assert "Mira este fallo en la interfaz" in call_kwargs["prompt"]
    assert ".antigravity_inbox" in call_kwargs["prompt"]
    assert "error_ui.png" in call_kwargs["prompt"]
    inbox_files = list((proj_a / ".antigravity_inbox").glob("*error_ui.png"))
    assert len(inbox_files) == 1


async def test_final_edit_telegram_error_does_not_drop_agent_reply(tmp_path: Path):
    controller, _, fake_runner, _, _ = build_fixture(tmp_path, allowed_user_id=777)
    fake_runner.run_turn.return_value = AgyRunResult(
        text="Respuesta crítica que no debe perderse",
        conversation_id="conv-safe-1",
        steps=["📖 read_file: app.py"],
        return_code=0,
    )

    upd = make_update(user_id=777, text="Haz el informe")
    orig_reply = upd.effective_message.reply_text

    async def reply_with_failing_progress_edit(text: str, reply_markup=None, parse_mode=None):
        res = await orig_reply(text, reply_markup=reply_markup, parse_mode=parse_mode)
        if isinstance(res, FakeProgressMessage):
            async def broken_edit(*args, **kwargs):
                raise BadRequest("Message to edit not found")
            res.edit_text = broken_edit  # type: ignore[method-assign]
        return res

    upd.effective_message.reply_text = reply_with_failing_progress_edit  # type: ignore[method-assign]

    await controller.handle_prompt(upd, SimpleNamespace(args=[]))

    texts = [r["text"] for r in upd.effective_message.replies]
    assert any("Respuesta crítica que no debe perderse" in t for t in texts)


async def test_mid_run_project_switch_keeps_conversation_on_original_workspace(tmp_path: Path):
    controller, state, fake_runner, proj_a, proj_b = build_fixture(tmp_path, allowed_user_id=777)

    async def run_and_switch(**kwargs):
        # User switches active_project to proj_b while proj_a turn is running
        state.set_active_project(proj_b)
        return AgyRunResult(
            text="Terminado en A",
            conversation_id="conv-belongs-to-a",
            steps=[],
            return_code=0,
        )

    fake_runner.run_turn.side_effect = run_and_switch
    upd = make_update(user_id=777, text="Trabaja en A")
    await controller.handle_prompt(upd, SimpleNamespace(args=[]))

    assert state.get_conversation_id(proj_b) is None
    assert state.get_conversation_id(proj_a) == "conv-belongs-to-a"


async def test_exec_plan_blocked_after_new_conversation_and_message_not_modified_ignored(tmp_path: Path):
    controller, state, fake_runner, _, _ = build_fixture(tmp_path, allowed_user_id=777)
    state.clear_conversation()

    # Tapping stale exec_plan when there is no plan or conversation must NOT invoke runner blindly
    cb_plan = make_update(user_id=777, callback_data="exec_plan")
    await controller.handle_callback(cb_plan, SimpleNamespace(args=[]))
    fake_runner.run_turn.assert_not_awaited()
    assert "plan" in cb_plan.effective_message.replies[-1]["text"].lower()

    # Tapping already-selected mode button raising Message is not modified must not crash
    cb_mode = make_update(user_id=777, callback_data=f"mode:{state.mode}")
    cb_mode.callback_query.edit_message_text.side_effect = BadRequest("Message is not modified")
    await controller.handle_callback(cb_mode, SimpleNamespace(args=[]))


async def test_screenshot_falls_back_to_document_on_photo_bad_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import io
    from PIL import Image
    import src.handlers as handlers_mod

    def fake_capture_bytes() -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (400, 300), color=(10, 20, 30)).save(buf, format="JPEG")
        return buf.getvalue()

    monkeypatch.setattr(handlers_mod, "capture_screen_bytes", fake_capture_bytes)

    controller, _, _, _, _ = build_fixture(tmp_path, allowed_user_id=777)
    upd = make_update(user_id=777, text="/captura")
    upd.effective_message.fail_photo = True

    await controller.handle_screenshot(upd, SimpleNamespace(args=[]))

    assert len(upd.effective_message.photos) == 0
    assert len(upd.effective_message.documents) == 1


async def test_clear_command_deletes_recent_and_tracked_messages_and_resets_conversation(tmp_path: Path):
    controller, state, _, _, _ = build_fixture(tmp_path, allowed_user_id=777)
    state.set_conversation_id("conv-to-clear")
    state.record_message_ids([10, 11, 12])

    fake_bot = SimpleNamespace(
        delete_messages=AsyncMock(return_value=True),
        delete_message=AsyncMock(return_value=True),
    )

    upd = make_update(user_id=777, text="/clear")
    upd.effective_message.message_id = 250
    ctx = SimpleNamespace(args=[], bot=fake_bot)

    await controller.handle_clear(upd, ctx)

    assert fake_bot.delete_messages.await_count >= 1
    deleted_ids: set[int] = set()
    for call in fake_bot.delete_messages.await_args_list:
        batch = call.kwargs.get("message_ids") or call.args[1]
        assert len(batch) <= 100
        deleted_ids.update(batch)

    # Tracked IDs and the /clear message itself (250) must be included in deletion batches
    assert {10, 11, 12, 250}.issubset(deleted_ids)
    # Conversation must be reset
    assert state.get_conversation_id() is None
    # A single fresh confirmation message is posted and its ID recorded for next /clear
    assert len(upd.effective_message.replies) == 1
    assert "limpi" in upd.effective_message.replies[0]["text"].lower()


async def test_transient_timeout_on_send_retries_and_still_completes_prompt(tmp_path: Path):
    controller, _, fake_runner, _, _ = build_fixture(tmp_path, allowed_user_id=777)
    controller._retry_base_delay = 0.01  # fast test backoff
    fake_runner.run_turn.return_value = AgyRunResult(
        text="Resultado tras microcorte de red",
        conversation_id="conv-retry-1",
        steps=["💻 run_command: pytest"],
        return_code=0,
    )

    upd = make_update(user_id=777, text="Ejecuta los tests")
    # Simulate 2 transient ConnectTimeouts on initial reply_text before succeeding on 3rd try
    upd.effective_message.timeouts_remaining = 2

    await controller.handle_prompt(upd, SimpleNamespace(args=[]))

    fake_runner.run_turn.assert_awaited_once()
    texts = [r["text"] for r in upd.effective_message.replies]
    assert any("Resultado tras microcorte de red" in t for t in texts)


async def test_initial_progress_timeout_exhaustion_still_runs_turn_and_delivers_answer(tmp_path: Path):
    controller, _, fake_runner, _, _ = build_fixture(tmp_path, allowed_user_id=777)
    controller._retry_base_delay = 0.01
    upd = make_update(user_id=777, text="Haz la tarea igualmente")
    # All 3 attempts for initial progress message time out, then network recovers during run_turn
    upd.effective_message.timeouts_remaining = 3

    async def run_and_recover(**kwargs):
        upd.effective_message.timeouts_remaining = 0
        on_prog = kwargs.get("on_progress")
        if on_prog:
            await on_prog(["📖 read_file: a.py"], "...")
        return AgyRunResult(
            text="Tarea terminada pese al fallo inicial de red",
            conversation_id="conv-rec-1",
            steps=["📖 read_file: a.py"],
            return_code=0,
        )

    fake_runner.run_turn.side_effect = run_and_recover
    await controller.handle_prompt(upd, SimpleNamespace(args=[]))

    fake_runner.run_turn.assert_awaited_once()
    texts = [r["text"] for r in upd.effective_message.replies]
    assert any("Tarea terminada pese al fallo inicial de red" in t for t in texts)


def test_build_application_registers_error_handler(tmp_path: Path):
    from src.main import build_application

    proj = tmp_path / "proj"
    proj.mkdir()
    cfg = BotConfig(
        bot_token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
        allowed_user_id=777,
        agy_bin=tmp_path / "agy.exe",
        projects_root=proj,
        app_data_dir=None,
        task_timeout_sec=60,
        state_file=tmp_path / "state.json",
    )
    app = build_application(cfg)
    assert len(app.error_handlers) >= 1


async def test_model_selector_menu_pagination_selection_and_prompt_forwarding(tmp_path: Path):
    from src.agy_runner import ModelOption

    controller, state, fake_runner, _, _ = build_fixture(tmp_path, allowed_user_id=777)
    sample_models = [
        ModelOption(id=f"model-{i}", label=f"Modelo Especial {i}") for i in range(11)
    ]
    fake_runner.list_models = AsyncMock(return_value=sample_models)
    fake_runner.run_turn.return_value = AgyRunResult(
        text="Respuesta con modelo elegido",
        conversation_id="conv-mod-1",
        steps=[],
        return_code=0,
    )

    # Open /model menu (page 0)
    upd_menu = make_update(user_id=777, text="/model")
    await controller.handle_model(upd_menu, SimpleNamespace(args=[]))
    first_reply = upd_menu.effective_message.replies[-1]
    kb_buttons = [b.callback_data for row in first_reply["reply_markup"].inline_keyboard for b in row]
    assert "msel:0" in kb_buttons
    assert "mpage:1" in kb_buttons  # 11 models -> paginated across 2 pages

    # Navigate to page 1 in-place
    cb_page = make_update(user_id=777, callback_data="mpage:1")
    await controller.handle_callback(cb_page, SimpleNamespace(args=[]))
    cb_page.callback_query.edit_message_text.assert_awaited_once()
    page1_kb = cb_page.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    page1_buttons = [b.callback_data for row in page1_kb.inline_keyboard for b in row]
    assert "msel:10" in page1_buttons

    # Select model index 10 ("model-10" / "Modelo Especial 10")
    cb_sel = make_update(user_id=777, callback_data="msel:10")
    await controller.handle_callback(cb_sel, SimpleNamespace(args=[]))
    assert state.model == "model-10"

    # Panel now reflects human-readable label "Modelo Especial 10"
    upd_start = make_update(user_id=777, text="/start")
    await controller.handle_start(upd_start, SimpleNamespace(args=[]))
    assert "Modelo Especial 10" in upd_start.effective_message.replies[-1]["text"]

    # Prompt execution forwards state.model == "model-10" to runner.run_turn
    upd_prompt = make_update(user_id=777, text="Analiza arquitectura")
    await controller.handle_prompt(upd_prompt, SimpleNamespace(args=[]))
    assert fake_runner.run_turn.call_args.kwargs["model"] == "model-10"

    # Reset back to automatic default via mreset callback
    cb_reset = make_update(user_id=777, callback_data="mreset")
    await controller.handle_callback(cb_reset, SimpleNamespace(args=[]))
    assert state.model is None


async def test_history_and_usage_commands_and_callbacks(tmp_path: Path):
    from src.agy_runner import QuotaEntry, SavedConversation

    controller, state, fake_runner, _, _ = build_fixture(tmp_path, allowed_user_id=777)
    sample_convs = [
        SavedConversation(
            id=f"00000000-0000-0000-0000-00000000000{i}",
            size="1.1 MB",
            modified=f"2026-12-07 10:0{9 - i}",
            status="idle",
            title=f"Conversación guardada {i}",
        )
        for i in range(8)
    ]
    sample_quotas = [
        QuotaEntry("Gemini Models", "Weekly Limit Remaining", 67, "2026-12-13T10:14:05Z"),
        QuotaEntry("Claude and GPT models", "Five Hour Limit Remaining", 100, None),
    ]
    fake_runner.list_conversations = AsyncMock(return_value=sample_convs)
    fake_runner.get_usage = AsyncMock(return_value=sample_quotas)
    fake_runner.run_turn.return_value = AgyRunResult(
        text="Continuando conversación retomada",
        conversation_id=sample_convs[7].id,
        steps=[],
        return_code=0,
    )

    # 1. /history shows paginated conversation buttons (6 per page -> 2 pages)
    upd_hist = make_update(user_id=777, text="/history")
    await controller.handle_history(upd_hist, SimpleNamespace(args=[]))
    hist_kb = upd_hist.effective_message.replies[-1]["reply_markup"]
    hist_cbs = [b.callback_data for row in hist_kb.inline_keyboard for b in row]
    assert "hsel:0" in hist_cbs
    assert "hpage:1" in hist_cbs

    # Navigate to page 1 and pick conversation index 7
    cb_hpage = make_update(user_id=777, callback_data="hpage:1")
    await controller.handle_callback(cb_hpage, SimpleNamespace(args=[]))
    p1_kb = cb_hpage.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    p1_cbs = [b.callback_data for row in p1_kb.inline_keyboard for b in row]
    assert "hsel:7" in p1_cbs

    cb_hsel = make_update(user_id=777, callback_data="hsel:7")
    await controller.handle_callback(cb_hsel, SimpleNamespace(args=[]))
    assert state.get_conversation_id() == sample_convs[7].id

    # Next prompt resumes that exact conversation
    upd_prompt = make_update(user_id=777, text="Sigue por donde íbamos")
    await controller.handle_prompt(upd_prompt, SimpleNamespace(args=[]))
    assert fake_runner.run_turn.call_args.kwargs["conversation_id"] == sample_convs[7].id

    # 2. /usage displays quota percentages and refresh callback edits in-place
    upd_usage = make_update(user_id=777, text="/usage")
    await controller.handle_usage(upd_usage, SimpleNamespace(args=[]))
    usage_text = upd_usage.effective_message.replies[-1]["text"]
    assert "67%" in usage_text
    assert "Gemini Models" in usage_text

    cb_uref = make_update(user_id=777, callback_data="refresh_usage")
    await controller.handle_callback(cb_uref, SimpleNamespace(args=[]))
    cb_uref.callback_query.edit_message_text.assert_awaited_once()




async def test_panel_navigation_edits_in_place_and_open_panel_sends_fresh_message(tmp_path: Path):
    controller, _, _, _, _ = build_fixture(tmp_path, allowed_user_id=777)

    # Opening projects or modes from the panel edits in-place with a back button
    cb_proj = make_update(user_id=777, callback_data="menu_projects")
    await controller.handle_callback(cb_proj, SimpleNamespace(args=[]))
    cb_proj.callback_query.edit_message_text.assert_awaited_once()
    kb_proj = cb_proj.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
    proj_cbs = [b.callback_data for row in kb_proj.inline_keyboard for b in row]
    assert "menu_home" in proj_cbs

    cb_modes = make_update(user_id=777, callback_data="menu_modes")
    await controller.handle_callback(cb_modes, SimpleNamespace(args=[]))
    cb_modes.callback_query.edit_message_text.assert_awaited_once()

    cb_home = make_update(user_id=777, callback_data="menu_home")
    await controller.handle_callback(cb_home, SimpleNamespace(args=[]))
    cb_home.callback_query.edit_message_text.assert_awaited_once()
    assert "Panel Antigravity" in cb_home.callback_query.edit_message_text.call_args.args[0]

    # open_panel from a response toolbar sends a new panel message instead of overwriting the response
    cb_open = make_update(user_id=777, callback_data="open_panel")
    await controller.handle_callback(cb_open, SimpleNamespace(args=[]))
    assert len(cb_open.effective_message.replies) == 1
    assert "Panel Antigravity" in cb_open.effective_message.replies[0]["text"]


async def test_interactive_git_diff_inspector_navigates_files_in_place(tmp_path: Path):
    import subprocess

    controller, state, _, proj_a, _ = build_fixture(tmp_path, allowed_user_id=777)
    subprocess.run(["git", "init"], cwd=proj_a, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=proj_a, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=proj_a, check=True)
    (proj_a / "a.py").write_text("x = 1\n", encoding="utf-8")
    (proj_a / "b.py").write_text("y = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=proj_a, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=proj_a, check=True, capture_output=True)

    (proj_a / "a.py").write_text("x = 42\n", encoding="utf-8")
    (proj_a / "b.py").write_text("y = 99\n", encoding="utf-8")

    # /diff sends mobile card with per-file buttons
    diff_upd = make_update(user_id=777, text="/diff")
    await controller.handle_diff(diff_upd, SimpleNamespace(args=[]))
    assert len(diff_upd.effective_message.replies) == 1
    reply = diff_upd.effective_message.replies[0]
    assert reply["parse_mode"] == "HTML"
    cbs = [b.callback_data for row in reply["reply_markup"].inline_keyboard for b in row]
    assert "diff_file:0" in cbs
    assert "diff_file:1" in cbs

    # Tapping diff_file:0 edits in-place to show clean diff + prev/next + back button
    cb_file = make_update(user_id=777, callback_data="diff_file:0")
    await controller.handle_callback(cb_file, SimpleNamespace(args=[]))
    cb_file.callback_query.edit_message_text.assert_awaited_once()
    file_text = cb_file.callback_query.edit_message_text.call_args.args[0]
    assert '<pre><code class="language-diff">' in file_text
    assert "+x = 42" in file_text
    file_kb = cb_file.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
    file_cbs = [b.callback_data for row in file_kb.inline_keyboard for b in row]
    assert "diff_back" in file_cbs
    assert "diff_file:1" in file_cbs

    # Tapping diff_back returns to summary list in-place
    cb_back = make_update(user_id=777, callback_data="diff_back")
    await controller.handle_callback(cb_back, SimpleNamespace(args=[]))
    cb_back.callback_query.edit_message_text.assert_awaited_once()
    back_text = cb_back.callback_query.edit_message_text.call_args.args[0]
    assert "Cambios en" in back_text





