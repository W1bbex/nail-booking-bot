from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def build_pagination_row(
    prefix: str,
    page: int,
    total_items: int,
    page_size: int,
) -> list[InlineKeyboardButton]:
    """Build standard previous/current/next inline pagination buttons when items span >1 page."""
    total_pages = max(1, (total_items + page_size - 1) // page_size)
    if total_pages <= 1:
        return []
    cur_page = max(0, min(page, total_pages - 1))
    nav_row: list[InlineKeyboardButton] = []
    if cur_page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text=f"← Стр. {cur_page}",
                callback_data=f"{prefix}:{cur_page - 1}",
                style="primary",
            )
        )
    nav_row.append(
        InlineKeyboardButton(
            text=f"{cur_page + 1}/{total_pages}",
            callback_data=f"{prefix}:{cur_page}",
            style="primary",
        )
    )
    if cur_page + 1 < total_pages:
        nav_row.append(
            InlineKeyboardButton(
                text=f"Стр. {cur_page + 2} →",
                callback_data=f"{prefix}:{cur_page + 1}",
                style="primary",
            )
        )
    return nav_row


def back_to_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Главное меню",
                    callback_data="nav:main",
                    style="primary",
                )
            ]
        ]
    )
