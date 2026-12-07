from __future__ import annotations

from dataclasses import dataclass
from dotenv import dotenv_values
import os
from pathlib import Path

PLACEHOLDER_TOKEN = "PEGA_AQUI_TU_TOKEN_DE_BOTFATHER"
ALLOWED_AGY_SUFFIXES = {".exe", ".py", ""}


def _parse_bool(raw: str, default: bool) -> bool:
    val = raw.strip().lower()
    if not val:
        return default
    if val in {"1", "true", "yes", "si", "sí", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    return default


@dataclass(frozen=True)
class BotConfig:
    bot_token: str
    allowed_user_id: int | None
    agy_bin: Path
    projects_root: Path
    app_data_dir: Path | None
    task_timeout_sec: int
    state_file: Path
    allow_yolo_mode: bool = False
    enable_screenshots: bool = True
    max_attachment_mb: int = 10
    allow_self_edit: bool = True
    bot_dir: Path | None = None


def load_config(env_file: Path | None = None, base_dir: Path | None = None) -> BotConfig:
    root = (base_dir or Path(__file__).resolve().parent.parent).resolve()
    target_env = env_file or (root / ".env")
    values: dict[str, str] = {}

    if target_env.exists():
        for k, v in dotenv_values(target_env).items():
            if v is not None:
                values[k] = v

    def get_val(key: str, default: str = "") -> str:
        if key in values:
            return values[key].strip()
        if key in os.environ:
            return os.environ[key].strip()
        return default.strip()

    token = get_val("TELEGRAM_BOT_TOKEN")
    if not token or token == PLACEHOLDER_TOKEN:
        raise ValueError(
            "TELEGRAM_BOT_TOKEN no está configurado. Copia .env.example a .env y pega el token de @BotFather."
        )

    raw_user_id = get_val("TELEGRAM_ALLOWED_USER_ID")
    allowed_user_id: int | None = None
    if raw_user_id:
        try:
            parsed_id = int(raw_user_id)
        except ValueError as exc:
            raise ValueError(
                f"TELEGRAM_ALLOWED_USER_ID debe ser tu ID numérico de Telegram, no '{raw_user_id}'."
            ) from exc
        if parsed_id > 0:
            allowed_user_id = parsed_id

    default_agy = Path.home() / ".gemini" / "bin" / "agy.exe"
    raw_agy = get_val("AGY_BIN_PATH")
    agy_bin = Path(raw_agy) if raw_agy else default_agy
    if agy_bin.suffix.lower() not in ALLOWED_AGY_SUFFIXES:
        raise ValueError(
            f"AGY_BIN_PATH debe apuntar directamente a un ejecutable .exe (no scripts shell): {agy_bin}"
        )

    default_projects = Path.home() / "Desktop" / "Proyectos"
    raw_projects = get_val("PROJECTS_ROOT_DIR")
    projects_root = Path(raw_projects) if raw_projects else default_projects

    if "ANTIGRAVITY_APP_DATA_DIR" in values or "ANTIGRAVITY_APP_DATA_DIR" in os.environ:
        raw_app_data = get_val("ANTIGRAVITY_APP_DATA_DIR", "")
    else:
        raw_app_data = str(Path.home() / ".gemini" / "antigravity")
    app_data_dir = Path(raw_app_data) if raw_app_data else None

    raw_timeout = get_val("TASK_TIMEOUT_SEC", "1800")
    task_timeout_sec = max(0, int(raw_timeout))

    allow_yolo_mode = _parse_bool(get_val("ALLOW_YOLO_MODE", "false"), default=False)
    enable_screenshots = _parse_bool(get_val("ENABLE_SCREENSHOTS", "true"), default=True)
    max_attachment_mb = max(1, min(20, int(get_val("MAX_ATTACHMENT_MB", "10") or "10")))
    allow_self_edit = _parse_bool(get_val("ALLOW_SELF_EDIT", "true"), default=True)

    state_file = root / "data" / "state.json"

    return BotConfig(
        bot_token=token,
        allowed_user_id=allowed_user_id,
        agy_bin=agy_bin,
        projects_root=projects_root,
        app_data_dir=app_data_dir,
        task_timeout_sec=task_timeout_sec,
        state_file=state_file,
        allow_yolo_mode=allow_yolo_mode,
        enable_screenshots=enable_screenshots,
        max_attachment_mb=max_attachment_mb,
        allow_self_edit=allow_self_edit,
        bot_dir=root,
    )
