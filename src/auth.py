from __future__ import annotations

from typing import Literal

AccessStatus = Literal["allowed", "bootstrap", "denied"]


def check_access(
    user_id: int | None,
    allowed_user_id: int | None,
    chat_type: str | None = "private",
    chat_id: int | None = None,
) -> AccessStatus:
    """Validate incoming Telegram user and ensure strictly 1-on-1 private chat."""
    if chat_type is not None and chat_type != "private":
        return "denied"
    if not allowed_user_id or allowed_user_id <= 0:
        return "bootstrap"
    if user_id is None or user_id != allowed_user_id:
        return "denied"
    if chat_id is not None and chat_id != allowed_user_id:
        return "denied"
    return "allowed"
