from typing import Any, Optional

from aiogram.exceptions import TelegramBadRequest

from core.logger import setup_logger

logger = setup_logger("handlers.telegram_utils")

_HARMLESS_EDIT_MARKERS = (
    "message is not modified",
    "message to edit not found",
    "message can't be edited",
)


async def safe_edit_text(
    message: Any,
    text: str,
    *,
    reply_markup: Any = None,
    parse_mode: Optional[str] = "HTML",
) -> bool:
    """Edit message text, ignoring harmless Telegram edit errors and logging unexpected ones."""
    if message is None:
        return False
    try:
        await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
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
