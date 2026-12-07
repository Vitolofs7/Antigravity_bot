# Telegram Antigravity Bot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans with superpowers:test-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a private, single-owner Python Telegram bot on Windows that sends tasks to `agy.exe` in streaming mode, updates progress live in Telegram, manages workspaces/conversations/modes, and delivers results (agent reply, git diffs, and screenshots).

**Architecture:** An `asyncio` bot built on `python-telegram-bot` v21+ using long polling. User messages invoke `agy.exe -p --output-format stream-json` inside the selected project directory while an NDJSON stream parser feeds throttled progress updates to Telegram and persists `conversation_id` per workspace in `data/state.json`.

**Tech Stack:** Python 3.14, `python-telegram-bot>=21.6`, `python-dotenv>=1.0`, `Pillow>=11.0`, `pytest>=8.3`, `pytest-asyncio>=0.24`.

**Spec:** `docs/superpowers/specs/2026-12-06-telegram-antigravity-bot-design.md`

## Global Constraints

- Windows OS compatibility: explicit UTF-8 subprocess decoding (`encoding="utf-8"`, `errors="replace"`, `PYTHONIOENCODING=utf-8`), `stdin=subprocess.DEVNULL` so `agy.exe` never hangs waiting for terminal input, and process-tree termination (`taskkill /F /T /PID`) on cancel/timeout.
- Strict owner-only access via `TELEGRAM_ALLOWED_USER_ID` (when unset or `0`, bootstrap mode logs/replies only with instructions showing the caller's numeric `user_id` and executes zero system/agent actions).
- Telegram limits: split text messages cleanly at <= 4000 chars; throttle `edit_message_text` calls to >= 2.0 seconds apart and ignore `BadRequest: Message is not modified` / obey `RetryAfter`.
- Single active `agy.exe` execution at a time with cancellation support (`/stop` or inline button).

## Review Focus

- Malformed or unexpected NDJSON lines from `agy.exe` (e.g., Go `glog` lines on stdout/stderr, unknown event shapes, or non-JSON lines) must never crash the stream reader; valid events continue and diagnostic text is preserved on error.
- Concurrent messages sent while a task is already running must not spawn a second `agy.exe` on the same workspace or corrupt `state.json`.
- Path traversal or invalid directories passed to `/project <path>` must validate `Path.is_dir()` and resolve cleanly on Windows.
- Long Markdown outputs with unclosed backticks from LLM responses must fall back to plain-text `send_message` if Telegram rejects `ParseMode.MARKDOWN`.
- Empty `TELEGRAM_ALLOWED_USER_ID` on first run must never allow command/prompt execution — only display the sender's Telegram user ID so the owner can paste it into `.env`.

---

### Task 1: Project Scaffolding & Virtual Environment

**Files:**
- Create: `.gitignore`, `.env.example`, `requirements.txt`, `pyproject.toml`, `src/__init__.py`, `tests/__init__.py`

- [ ] **Step 1:** Create packaging/configuration files and initialize `.venv` with `python -m venv .venv`, installing `requirements.txt`.
- [ ] **Step 2:** Verify `pytest` runs cleanly (0 tests collected, exit code 5 or 0).
- [ ] **Step 3:** Commit scaffolding and spec/plan.

### Task 2: Config, Owner Authorization & Persistent State

**Files:**
- Create: `src/config.py`, `src/auth.py`, `src/state.py`
- Test: `tests/test_config_auth_state.py`

**Interfaces:**
- Produces:
  - `BotConfig` dataclass (`bot_token: str`, `allowed_user_id: int | None`, `agy_bin: Path`, `projects_root: Path`, `app_data_dir: Path | None`, `task_timeout_sec: int`, `state_file: Path`) + `load_config(env_file: Path | None = None) -> BotConfig`
  - `check_access(user_id: int | None, allowed_user_id: int | None) -> Literal["allowed", "bootstrap", "denied"]`
  - `BotState` manager (`active_project: Path`, `mode: Literal["plan", "auto", "yolo"]`, `model: str | None`, `conversations: dict[str, str]`, `recent_projects: list[str]`, `last_plan_prompt: str | None`) with atomic save/load (`get_conversation_id()`, `set_conversation_id()`, `clear_conversation()`, `set_active_project()`, `list_candidate_projects(projects_root: Path)`).

- [ ] **Step 1:** Write failing tests in `tests/test_config_auth_state.py` covering config defaults, bootstrap vs allowed vs denied auth, atomic state persistence, per-project conversation mapping, and directory validation.
- [ ] **Step 2:** Run `pytest tests/test_config_auth_state.py -v` and confirm FAIL.
- [ ] **Step 3:** Implement `src/config.py`, `src/auth.py`, and `src/state.py`.
- [ ] **Step 4:** Run `pytest tests/test_config_auth_state.py -v` and confirm PASS.
- [ ] **Step 5:** Commit.

### Task 3: Async `agy.exe` Stream Runner & Process Cancellation

**Files:**
- Create: `src/agy_runner.py`
- Test: `tests/test_agy_runner.py`

**Interfaces:**
- Consumes: `BotConfig`
- Produces:
  - `AgyRunResult` dataclass (`text: str`, `conversation_id: str | None`, `steps: list[str]`, `return_code: int`, `cancelled: bool`, `error_output: str`)
  - `build_agy_command(agy_bin: Path, prompt: str, mode: str, conversation_id: str | None = None, model: str | None = None) -> list[str]`
  - `parse_stream_event(line: str) -> ParsedEvent` (handles `step_update`, tool/action events, `result`, nested `conversation_id`, and non-JSON log lines without raising)
  - `AgyRunner` class (`is_running: bool`, `run_turn(...) -> AgyRunResult`, `cancel() -> bool`) using `asyncio.create_subprocess_exec` and Windows `taskkill /F /T /PID` tree cleanup.

- [ ] **Step 1:** Write failing tests in `tests/test_agy_runner.py` covering command flag generation for `plan`/`auto`/`yolo`, NDJSON parsing (including malformed Go log lines, streaming text deltas, tool calls, and `conversation_id` extraction), live progress callback throttling, concurrent-run guard, and cancellation using a real Python helper subprocess on Windows.
- [ ] **Step 2:** Run `pytest tests/test_agy_runner.py -v` and confirm FAIL.
- [ ] **Step 3:** Implement `src/agy_runner.py`.
- [ ] **Step 4:** Run `pytest tests/test_agy_runner.py -v` and confirm PASS.
- [ ] **Step 5:** Commit.

### Task 4: Formatters, Git Change Summary & Screenshot Helper

**Files:**
- Create: `src/formatters.py`, `src/git_utils.py`, `src/screen_utils.py`
- Test: `tests/test_utils.py`

**Interfaces:**
- Produces:
  - `split_telegram_text(text: str, limit: int = 4000) -> list[str]`
  - `format_progress_message(project_name: str, mode: str, steps: list[str], elapsed_sec: float, partial_text: str = "") -> str`
  - `ProgressThrottler(min_interval_sec: float = 2.0)`
  - `inspect_git_changes(workspace: Path) -> GitSummary` (`is_repo: bool`, `status_short: str`, `diff_stat: str`, `full_diff: str`, `has_changes: bool`)
  - `capture_screen_png(output_path: Path) -> Path`

- [ ] **Step 1:** Write failing tests in `tests/test_utils.py` covering long text chunking on line/code boundaries, progress formatting, throttler timing/deduplication, real temporary Git repo status/diff inspection (and non-Git folder handling), and screenshot capture helper.
- [ ] **Step 2:** Run `pytest tests/test_utils.py -v` and confirm FAIL.
- [ ] **Step 3:** Implement `src/formatters.py`, `src/git_utils.py`, and `src/screen_utils.py`.
- [ ] **Step 4:** Run `pytest tests/test_utils.py -v` and confirm PASS.
- [ ] **Step 5:** Commit.

### Task 5: Telegram Bot Handlers, Attachments, Inline Buttons & Entry Point

**Files:**
- Create: `src/handlers.py`, `src/main.py`
- Test: `tests/test_handlers.py`

**Interfaces:**
- Consumes: `BotConfig`, `check_access`, `BotState`, `AgyRunner`, `formatters`, `git_utils`, `screen_utils`
- Produces:
  - `BotController` (`handle_start`, `handle_projects`, `handle_project_arg`, `handle_new`, `handle_mode`, `handle_diff`, `handle_screenshot`, `handle_stop`, `handle_prompt`, `handle_attachment`, `handle_callback`)
  - `build_application(config: BotConfig) -> Application` in `src/main.py`

- [ ] **Step 1:** Write failing async tests in `tests/test_handlers.py` covering unauthorized rejection, bootstrap user-ID reply, `/status`, `/projects` selection callback, `/mode` switching, prompt execution with live progress + final result + Plan-to-Auto `[▶️ Ejecutar Plan]` callback, Markdown parse-error fallback to plain text, concurrent-run rejection, `/stop` cancellation, and attachment saving into `.antigravity_inbox`.
- [ ] **Step 2:** Run `pytest tests/test_handlers.py -v` and confirm FAIL.
- [ ] **Step 3:** Implement `src/handlers.py` and `src/main.py`.
- [ ] **Step 4:** Run `pytest -v` across the entire test suite and confirm PASS.
- [ ] **Step 5:** Commit.

### Task 6: Windows Launch Scripts, Documentation & Final Verification

**Files:**
- Create: `setup.ps1`, `start_bot.bat`, `start_bot_hidden.vbs`, `README.md`

- [ ] **Step 1:** Create Windows convenience scripts (`setup.ps1`, `start_bot.bat`, `start_bot_hidden.vbs`) and Spanish `README.md` with step-by-step BotFather & `.env` setup.
- [ ] **Step 2:** Run full `pytest -v` and module import / startup dry-run check.
- [ ] **Step 3:** Commit and run independent code-review subagent pass.
