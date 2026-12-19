"""Telegram error classification, Retry-After extraction, and inline-keyboard sanitization."""

from __future__ import annotations

import math
from typing import Any

from aiogram.types import InlineKeyboardMarkup

_PERMANENT_TG_ERROR_MARKERS = (
    "bot was blocked",
    "user is deactivated",
    "chat not found",
    "chat_not_found",
    "bot can't initiate conversation",
    "peer_id_invalid",
    "have no rights to send",
    "forbidden:",
    "button_user_invalid",
    "button_user_privacy_restricted",
    "message is too long",
    "can't parse entities",
)

_BUTTON_USER_ERROR_MARKERS = (
    "button_user_invalid",
    "button_user_privacy_restricted",
)

_MISSING_MESSAGE_EDIT_MARKERS = (
    "message to edit not found",
    "message_id_invalid",
)

_UNEDITABLE_MESSAGE_EDIT_MARKERS = (
    "message can't be edited",
)

_HARMLESS_EDIT_ERROR_MARKERS = (
    ("message is not modified",)
    + _UNEDITABLE_MESSAGE_EDIT_MARKERS
    + _MISSING_MESSAGE_EDIT_MARKERS
)


def is_permanent_telegram_error(err: Exception | str) -> bool:
    """Return True when Telegram failure indicates an unreachable recipient or malformed payload."""
    msg = str(err).lower()
    return any(marker in msg for marker in _PERMANENT_TG_ERROR_MARKERS)


def is_missing_message_error(err: Exception | str) -> bool:
    """Return True when Telegram says the tracked message no longer exists."""
    msg = str(err).lower()
    return any(marker in msg for marker in _MISSING_MESSAGE_EDIT_MARKERS)


def is_unrecoverable_edit_error(err: Exception | str) -> bool:
    """Return True when the tracked message is gone or permanently uneditable by Telegram."""
    msg = str(err).lower()
    return any(
        marker in msg
        for marker in (_MISSING_MESSAGE_EDIT_MARKERS + _UNEDITABLE_MESSAGE_EDIT_MARKERS)
    )


def is_harmless_edit_error(err: Exception | str) -> bool:
    """Return True when Telegram edit failure means the card is already missing or unchanged."""
    msg = str(err).lower()
    return any(marker in msg for marker in _HARMLESS_EDIT_ERROR_MARKERS)


def extract_retry_after_seconds(err: Exception) -> int | None:
    """Extract positive retry_after seconds from Telegram rate-limit exceptions."""
    raw = getattr(err, "retry_after", None)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if math.isfinite(raw) and raw > 0:
            return max(1, math.ceil(raw))
    return None


def is_button_user_error(err: Exception | str) -> bool:
    """Return True when Telegram rejected an inline tg://user? button URL."""
    msg = str(err).lower()
    return any(marker in msg for marker in _BUTTON_USER_ERROR_MARKERS)


def strip_tg_user_buttons(reply_markup: Any) -> InlineKeyboardMarkup | None:
    """Remove tg://user? inline buttons when a recipient's privacy settings forbid them."""
    if not isinstance(reply_markup, InlineKeyboardMarkup):
        return None
    filtered_rows = []
    removed = False
    for row in reply_markup.inline_keyboard:
        kept = [
            btn for btn in row
            if not (isinstance(btn.url, str) and btn.url.startswith("tg://user?"))
        ]
        if len(kept) != len(row):
            removed = True
        if kept:
            filtered_rows.append(kept)
    if not removed:
        return None
    return InlineKeyboardMarkup(inline_keyboard=filtered_rows)


def record_retry_delay(retry_delays: list[int] | None, err: Exception) -> None:
    """Append positive Retry-After seconds from err to retry_delays when provided."""
    if retry_delays is None:
        return
    retry_after = extract_retry_after_seconds(err)
    if retry_after is not None:
        retry_delays.append(retry_after)


def is_delivery_handled(skip_keys: set[Any] | None, key: str, chat_id: int) -> bool:
    """Return True when a notification target key or chat_id is already handled."""
    if not skip_keys:
        return False
    return key in skip_keys or chat_id in skip_keys
