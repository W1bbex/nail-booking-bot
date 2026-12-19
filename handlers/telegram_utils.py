from __future__ import annotations

from typing import Any

from aiogram.exceptions import TelegramBadRequest

from core.logger import setup_logger
from ui.formatters import clamp_telegram_html

logger = setup_logger("handlers.telegram_utils")

_HARMLESS_EDIT_MARKERS = (
    "message is not modified",
    "message to edit not found",
    "message can't be edited",
)


def parse_callback_int(raw: str) -> int | None:
    """Parse a non-negative ASCII integer from a callback_data segment."""
    cleaned = raw.strip()
    if cleaned.isascii() and cleaned.isdigit():
        return int(cleaned)
    return None


def is_private_chat_event(event: Any) -> bool:
    """Return False when a Telegram message or callback originates from a non-private chat."""
    chat = getattr(event, "chat", None)
    if chat is None:
        msg = getattr(event, "message", None)
        chat = getattr(msg, "chat", None)
    chat_type = getattr(chat, "type", None)
    if isinstance(chat_type, str):
        return chat_type == "private"
    return True


def message_sync_skip_keys(message: Any) -> set[Any] | None:
    """Build sync_booking_messages skip_keys for an already-updated callback message."""
    chat = getattr(message, "chat", None)
    chat_id = getattr(chat, "id", None)
    msg_id = getattr(message, "message_id", None)
    if isinstance(chat_id, int) and isinstance(msg_id, int):
        return {f"sync:{chat_id}:{msg_id}"}
    return None


async def safe_edit_text(
    message: Any,
    text: str,
    *,
    reply_markup: Any = None,
    parse_mode: str | None = "HTML",
) -> bool:
    """Edit message text, ignoring harmless Telegram edit errors and logging unexpected ones."""
    if message is None:
        return False
    safe_text = clamp_telegram_html(text) if parse_mode == "HTML" else text
    try:
        await message.edit_text(safe_text, reply_markup=reply_markup, parse_mode=parse_mode)
        return True
    except TelegramBadRequest as err:
        err_text = str(err).lower()
        if any(marker in err_text for marker in _HARMLESS_EDIT_MARKERS):
            return False
        logger.warning(f"TelegramBadRequest during edit_text: {err}")
        return False
    except Exception as err:
        logger.warning(f"Unexpected error during edit_text: {err}")
        return False
