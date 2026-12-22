from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from core.config import settings
from core.models import build_booking_version_token
from ui.icons import ICONS

if TYPE_CHECKING:
    from core.models import Booking


def client_main_keyboard(is_admin: bool = False, webapp_url: str | None = None) -> InlineKeyboardMarkup:
    url = webapp_url or settings.public_url
    miniapp_url = f"{url.rstrip('/')}/miniapp/"

    rows = [
        # Hero row: WebApp Launch Button
        [
            InlineKeyboardButton(
                text="Открыть кабинет",
                web_app=WebAppInfo(url=miniapp_url),
                style="success",
                icon_custom_emoji_id=ICONS["booking"],
            )
        ],
        # 2-column navigation grid
        [
            InlineKeyboardButton(
                text="Мои записи",
                callback_data="nav:my_bookings",
                style="primary",
                icon_custom_emoji_id=ICONS["calendar"],
            ),
            InlineKeyboardButton(
                text="Услуги и цены",
                callback_data="nav:services",
                style="primary",
                icon_custom_emoji_id=ICONS["service"],
            ),
        ],
        [
            InlineKeyboardButton(
                text="О студии",
                callback_data="nav:about",
                style="primary",
                icon_custom_emoji_id=ICONS["info"],
            ),
            InlineKeyboardButton(
                text="Контакты",
                callback_data="nav:contact",
                style="primary",
                icon_custom_emoji_id=ICONS["user"],
            ),
        ],
    ]

    if is_admin:
        rows.append([
            InlineKeyboardButton(
                text="Управление студией в боте",
                callback_data="admin:menu",
                style="primary",
            )
        ])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def client_my_bookings_keyboard(bookings: Sequence[Booking]) -> InlineKeyboardMarkup:
    rows = []
    # Add cancel buttons for active upcoming appointments (capped for mobile ergonomics)
    active = [b for b in bookings if b.status in ("pending", "confirmed", "awaiting_client_choice")][:10]
    for b in active:
        v_token = build_booking_version_token(b)
        rows.append([
            InlineKeyboardButton(
                text=f"Отменить запись #{b.id}",
                callback_data=f"client_cancel:{b.id}:{v_token}",
                style="danger",
            )
        ])
    rows.append([
        InlineKeyboardButton(
            text="Главное меню",
            callback_data="nav:main",
            style="primary",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def client_cancel_confirmation_keyboard(
    booking_id: int,
    version_token: str | None = None,
) -> InlineKeyboardMarkup:
    confirm_cb = (
        f"client_cancel:{booking_id}:{version_token}:confirm"
        if version_token
        else f"client_cancel:{booking_id}:confirm"
    )
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Да, отменить запись", callback_data=confirm_cb, style="danger")],
        [InlineKeyboardButton(text="Оставить запись", callback_data="nav:my_bookings", style="primary", icon_custom_emoji_id=ICONS["back"])],
    ])


def client_reassign_choice_keyboard(booking_id: int, webapp_url: str | None = None) -> InlineKeyboardMarkup:
    url = webapp_url or settings.public_url
    miniapp_url = f"{url.rstrip('/')}/miniapp/?reassign_booking_id={booking_id}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Подобрать свободного мастера",
                    callback_data=f"client_accept_any:{booking_id}",
                    style="success",
                    icon_custom_emoji_id=ICONS.get("check"),
                )
            ],
            [
                InlineKeyboardButton(
                    text="Выбрать в приложении",
                    web_app=WebAppInfo(url=miniapp_url),
                    style="primary",
                    icon_custom_emoji_id=ICONS.get("booking"),
                )
            ],
        ]
    )


def master_claim_keyboard(booking_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Взять заказ",
                    callback_data=f"master_claim:{booking_id}",
                    style="success",
                    icon_custom_emoji_id=ICONS.get("check"),
                )
            ]
        ]
    )


def master_assigned_keyboard(
    booking_id: int,
    version_token: str | None = None,
) -> InlineKeyboardMarkup:
    decline_cb = (
        f"master_decline:{booking_id}:{version_token}"
        if version_token
        else f"master_decline:{booking_id}"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Отказаться от выполнения",
                    callback_data=decline_cb,
                    style="danger",
                )
            ]
        ]
    )


def master_decline_confirmation_keyboard(
    booking_id: int,
    version_token: str | None = None,
) -> InlineKeyboardMarkup:
    confirm_cb = (
        f"master_decline:{booking_id}:{version_token}:confirm"
        if version_token
        else f"master_decline:{booking_id}:confirm"
    )
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="Да, уверен — отказаться",
                callback_data=confirm_cb,
                style="danger",
            )
        ],
        [
            InlineKeyboardButton(
                text="Оставить заказ себе",
                callback_data=f"master_decline:{booking_id}:back",
                style="primary",
            )
        ],
    ])
