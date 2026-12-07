from pathlib import Path
import pytest

from src.config import BotConfig, load_config
from src.auth import check_access
from src.state import BotState


def test_load_config_reads_values_and_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_ID", raising=False)
    env_file = tmp_path / ".env"
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    agy_exe = tmp_path / "agy.exe"
    agy_exe.write_text("", encoding="utf-8")

    env_file.write_text(
        f"TELEGRAM_BOT_TOKEN=123456:ABCDEF\n"
        f"TELEGRAM_ALLOWED_USER_ID=987654321\n"
        f"AGY_BIN_PATH={agy_exe}\n"
        f"PROJECTS_ROOT_DIR={projects_dir}\n"
        f"ANTIGRAVITY_APP_DATA_DIR=\n"
        f"TASK_TIMEOUT_SEC=600\n",
        encoding="utf-8",
    )

    cfg = load_config(env_file=env_file, base_dir=tmp_path)
    assert isinstance(cfg, BotConfig)
    assert cfg.bot_token == "123456:ABCDEF"
    assert cfg.allowed_user_id == 987654321
    assert cfg.agy_bin == agy_exe
    assert cfg.projects_root == projects_dir
    assert cfg.app_data_dir is None
    assert cfg.task_timeout_sec == 600
    assert cfg.state_file == tmp_path / "data" / "state.json"


def test_load_config_rejects_missing_or_placeholder_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("TELEGRAM_BOT_TOKEN=PEGA_AQUI_TU_TOKEN_DE_BOTFATHER\n", encoding="utf-8")

    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
        load_config(env_file=env_file, base_dir=tmp_path)


def test_load_config_empty_allowed_user_enables_bootstrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_ID", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("TELEGRAM_BOT_TOKEN=123456:ABCDEF\nTELEGRAM_ALLOWED_USER_ID=\n", encoding="utf-8")

    cfg = load_config(env_file=env_file, base_dir=tmp_path)
    assert cfg.allowed_user_id is None


def test_check_access_handles_bootstrap_allowed_and_denied():
    assert check_access(user_id=111, allowed_user_id=None) == "bootstrap"
    assert check_access(user_id=111, allowed_user_id=0) == "bootstrap"
    assert check_access(user_id=111, allowed_user_id=111) == "allowed"
    assert check_access(user_id=222, allowed_user_id=111) == "denied"
    assert check_access(user_id=None, allowed_user_id=111) == "denied"


def test_bot_state_persists_projects_modes_and_scoped_conversations(tmp_path: Path):
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    state_file = tmp_path / "data" / "state.json"

    state = BotState.load(state_file=state_file, default_project=proj_a)
    assert state.active_project == proj_a.resolve()
    assert state.mode == "auto"
    assert state.get_conversation_id() is None

    state.set_conversation_id("conv-a-1")
    state.set_mode("plan")
    state.set_last_plan_prompt("Refactor auth module")

    # Switch to project B -> independent conversation
    state.set_active_project(proj_b)
    assert state.active_project == proj_b.resolve()
    assert state.get_conversation_id() is None
    state.set_conversation_id("conv-b-1")

    # Reload from disk and verify persistence
    reloaded = BotState.load(state_file=state_file, default_project=proj_a)
    assert reloaded.active_project == proj_b.resolve()
    assert reloaded.mode == "plan"
    assert reloaded.get_conversation_id() == "conv-b-1"

    # Switch back to project A -> restores conv-a-1
    reloaded.set_active_project(proj_a)
    assert reloaded.get_conversation_id() == "conv-a-1"

    # Clear conversation only clears active project
    reloaded.clear_conversation()
    assert reloaded.get_conversation_id() is None
    assert reloaded.last_plan_prompt is None
    reloaded.set_active_project(proj_b)
    assert reloaded.get_conversation_id() == "conv-b-1"


def test_bot_state_rejects_nonexistent_or_file_project(tmp_path: Path):
    valid_dir = tmp_path / "valid"
    valid_dir.mkdir()
    some_file = tmp_path / "notes.txt"
    some_file.write_text("hi", encoding="utf-8")

    state = BotState.load(state_file=tmp_path / "state.json", default_project=valid_dir)

    with pytest.raises(ValueError):
        state.set_active_project(tmp_path / "missing_folder")

    with pytest.raises(ValueError):
        state.set_active_project(some_file)


def test_bot_state_conversations_scoped_to_explicit_project_and_new_epoch(tmp_path: Path):
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    state = BotState.load(state_file=tmp_path / "state.json", default_project=proj_a)

    # Simulate task starting on proj_a (epoch captured), then user switches to proj_b mid-run
    epoch_a = state.get_epoch(proj_a)
    state.set_active_project(proj_b)

    # Savingproj_a's conversation must NOT pollute proj_b
    state.set_conversation_id("conv-for-a", project=proj_a, expected_epoch=epoch_a)
    assert state.get_conversation_id(proj_b) is None
    assert state.get_conversation_id(proj_a) == "conv-for-a"

    # If user ran /new on proj_a mid-run (bumping epoch), stale run must not overwrite reset
    epoch_before_reset = state.get_epoch(proj_a)
    state.clear_conversation(proj_a)
    state.set_conversation_id("stale-conv", project=proj_a, expected_epoch=epoch_before_reset)
    assert state.get_conversation_id(proj_a) is None

    # Model persistence and reset
    state.set_model("gemini-4-carbon-high")
    reloaded = BotState.load(state_file=tmp_path / "state.json", default_project=proj_a)
    assert reloaded.model == "gemini-4-carbon-high"
    reloaded.set_model(None)
    reloaded2 = BotState.load(state_file=tmp_path / "state.json", default_project=proj_a)
    assert reloaded2.model is None


def test_list_candidate_projects_combines_root_and_recents(tmp_path: Path):
    root = tmp_path / "workspace_root"
    root.mkdir()
    sub1 = root / "alpha"
    sub2 = root / "beta"
    hidden = root / ".hidden"
    sub1.mkdir()
    sub2.mkdir()
    hidden.mkdir()
    (root / "loose_file.txt").write_text("x", encoding="utf-8")

    external = tmp_path / "external_proj"
    external.mkdir()

    state = BotState.load(state_file=tmp_path / "state.json", default_project=external)
    candidates = state.list_candidate_projects(root)

    assert external.resolve() in candidates
    assert sub1.resolve() in candidates
    assert sub2.resolve() in candidates
    assert hidden.resolve() not in candidates


def test_bot_state_enforces_allowed_root_boundary(tmp_path: Path):
    desktop = tmp_path / "Desktop"
    proyectos = desktop / "Proyectos"
    sibling = desktop / "Proyectos_privados"
    app_a = proyectos / "app_a"
    for d in (desktop, proyectos, sibling, app_a):
        d.mkdir(parents=True, exist_ok=True)

    state_file = tmp_path / "state.json"
    # Pre-populate state.json with stale Desktop paths outside Desktop/Proyectos
    state_file.write_text(
        '{"active_project": "' + str(desktop).replace("\\", "\\\\") + '", '
        '"recent_projects": ["' + str(desktop).replace("\\", "\\\\") + '", "' + str(app_a).replace("\\", "\\\\") + '"]}',
        encoding="utf-8",
    )

    state = BotState.load(
        state_file=state_file,
        default_project=None,
        allowed_root=proyectos,
    )
    # Stale Desktop active_project was rejected -> starts with None (no project selected)
    assert state.active_project is None
    assert str(desktop.resolve()) not in state.recent_projects

    # Candidate list shows ONLY subfolders inside Proyectos (never Proyectos itself!)
    candidates = state.list_candidate_projects(proyectos)
    assert proyectos.resolve() not in candidates
    assert app_a.resolve() in candidates

    # Selecting Proyectos root container itself MUST be rejected
    with pytest.raises(ValueError, match="Acceso restringido"):
        state.set_active_project(proyectos)

    # Switching to subfolder inside Proyectos succeeds
    state.set_active_project(app_a)
    assert state.active_project == app_a.resolve()

    # Switching to Desktop, parent traversal (..), or prefix-similar sibling MUST be rejected
    with pytest.raises(ValueError, match="Acceso restringido"):
        state.set_active_project(desktop)

    with pytest.raises(ValueError, match="Acceso restringido"):
        state.set_active_project(proyectos / "..")

    with pytest.raises(ValueError, match="Acceso restringido"):
        state.set_active_project(sibling)

