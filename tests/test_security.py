from __future__ import annotations

import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock
from PIL import Image
import pytest

from src.agy_runner import AgyRunResult, build_agy_command, build_sanitized_child_env
from src.auth import check_access
from src.config import BotConfig, load_config
from src.git_utils import inspect_git_changes, is_sensitive_path
from src.handlers import BotController
from src.screen_utils import capture_screen_bytes
from src.state import BotState
from tests.test_handlers import build_fixture, make_update


def test_sanitized_child_env_strips_telegram_tokens(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999999:SUPER_SECRET")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "12345")
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))

    env = build_sanitized_child_env(app_data_dir=None)
    assert "TELEGRAM_BOT_TOKEN" not in env
    assert "TELEGRAM_ALLOWED_USER_ID" not in env
    assert env["PYTHONIOENCODING"] == "utf-8"


def test_cli_argument_injection_blocked_in_command_and_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    agy = tmp_path / "agy.exe"

    with pytest.raises(ValueError, match="modelo inválido"):
        build_agy_command(agy, "Hola", mode="auto", model="--dangerously-skip-permissions")

    with pytest.raises(ValueError, match="conversación inválido"):
        build_agy_command(agy, "Hola", mode="auto", conversation_id="--flag-injection")

    # Prompts starting with '-' are prefixed with a space so pflag cannot parse them as CLI flags
    cmd = build_agy_command(agy, "--help", mode="plan")
    assert cmd[2] == " --help"

    # Shell script wrappers (.bat / .cmd) rejected in load_config
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=123:ABC\nAGY_BIN_PATH=C:\\evil\\wrapper.bat\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="AGY_BIN_PATH"):
        load_config(env_file=env_file, base_dir=tmp_path)


def test_private_chat_enforced_against_group_leaks():
    # Even when user_id matches owner, non-private chats or mismatched chat_ids are denied
    assert check_access(user_id=777, allowed_user_id=777, chat_type="group", chat_id=-10099) == "denied"
    assert check_access(user_id=777, allowed_user_id=777, chat_type="supergroup", chat_id=-10099) == "denied"
    assert check_access(user_id=777, allowed_user_id=777, chat_type="channel", chat_id=-10099) == "denied"
    assert check_access(user_id=777, allowed_user_id=777, chat_type="private", chat_id=888) == "denied"
    assert check_access(user_id=777, allowed_user_id=777, chat_type="private", chat_id=777) == "allowed"


def test_git_diff_redacts_env_and_secret_files(tmp_path: Path):
    assert is_sensitive_path(".env") is True
    assert is_sensitive_path(".env.production") is True
    assert is_sensitive_path("certs/private.key") is True
    assert is_sensitive_path("config/service_account.json") is True
    assert is_sensitive_path(".env.example") is False
    assert is_sensitive_path("src/secret_helper.py") is False

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    (repo / ".env").write_text("TELEGRAM_BOT_TOKEN=TOP_SECRET_VALUE_123\n", encoding="utf-8")
    (repo / "normal.txt").write_text("visible_content\n", encoding="utf-8")

    summary = inspect_git_changes(repo)
    env_entry = next(f for f in summary.files if f.path == ".env")
    normal_entry = next(f for f in summary.files if f.path == "normal.txt")

    assert "TOP_SECRET_VALUE_123" not in env_entry.diff_text
    assert "TOP_SECRET_VALUE_123" not in summary.full_diff
    assert "visible_content" in normal_entry.diff_text


def test_bot_self_directory_is_protected_and_yolo_does_not_persist(tmp_path: Path):
    proyectos = tmp_path / "Proyectos"
    bot_self = proyectos / "antigravity_bot"
    user_app = proyectos / "mi_web"
    for d in (proyectos, bot_self, user_app):
        d.mkdir(parents=True, exist_ok=True)

    state_file = tmp_path / "state.json"
    state_file.write_text('{"mode": "yolo"}', encoding="utf-8")

    state = BotState.load(
        state_file=state_file,
        default_project=None,
        allowed_root=proyectos,
        forbidden_dirs=(bot_self,),
    )
    # Starts with no project selected and saved 'yolo' downgraded to 'auto'
    assert state.active_project is None
    assert state.mode == "auto"

    # Proyectos container and forbidden dir excluded; only valid subfolders shown
    candidates = state.list_candidate_projects(proyectos)
    assert proyectos.resolve() not in candidates
    assert bot_self.resolve() not in candidates
    assert user_app.resolve() in candidates

    with pytest.raises(ValueError, match="protegida por seguridad"):
        state.set_active_project(bot_self)


def test_capture_screen_bytes_stays_in_memory(tmp_path: Path):
    raw_jpg = capture_screen_bytes(grabber=lambda: Image.new("RGB", (200, 100), color=(1, 2, 3)))
    assert raw_jpg.startswith(b"\xff\xd8")  # JPEG magic header
    assert list(tmp_path.iterdir()) == []


async def test_attachment_size_limit_and_inbox_gitignore_and_yolo_autorevert(tmp_path: Path):
    proj_root = tmp_path / "projects"
    proj_a = proj_root / "app_uno"
    proj_a.mkdir(parents=True)

    cfg = BotConfig(
        bot_token="123:TOKEN",
        allowed_user_id=777,
        agy_bin=tmp_path / "agy.exe",
        projects_root=proj_root,
        app_data_dir=None,
        task_timeout_sec=60,
        state_file=tmp_path / "state.json",
        allow_yolo_mode=True,
        max_attachment_mb=1,
    )
    state = BotState.load(cfg.state_file, default_project=proj_a)
    fake_runner = SimpleNamespace(
        is_running=False,
        run_turn=AsyncMock(
            return_value=AgyRunResult(text="OK", conversation_id="conv-1", steps=[], return_code=0)
        ),
        cancel=AsyncMock(return_value=True),
    )
    controller = BotController(config=cfg, state=state, runner=fake_runner)

    # 1. Oversized attachment (>1 MB) rejected before download
    big_doc = SimpleNamespace(
        file_name="huge.zip",
        file_size=5 * 1024 * 1024,
        get_file=AsyncMock(),
    )
    upd_big = make_update(user_id=777)
    upd_big.effective_message.document = big_doc
    await controller.handle_attachment(upd_big, SimpleNamespace(args=[]))
    big_doc.get_file.assert_not_awaited()
    assert "tamaño máximo" in upd_big.effective_message.replies[-1]["text"].lower()

    # 2. Valid attachment creates .antigravity_inbox/.gitignore
    async def fake_dl(custom_path: Path):
        Path(custom_path).write_bytes(b"hello")

    small_doc = SimpleNamespace(
        file_name="ok.txt",
        file_size=100,
        get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=fake_dl)),
    )
    upd_ok = make_update(user_id=777)
    upd_ok.effective_message.document = small_doc
    await controller.handle_attachment(upd_ok, SimpleNamespace(args=[]))
    assert (proj_a / ".antigravity_inbox" / ".gitignore").exists()

    # 3. YOLO mode auto-reverts to 'auto' after 1 turn
    state.set_mode("yolo")
    upd_yolo = make_update(user_id=777, text="Una tarea puntual")
    await controller.handle_prompt(upd_yolo, SimpleNamespace(args=[]))
    assert fake_runner.run_turn.call_args.kwargs["mode"] == "yolo"
    assert state.mode == "auto"
