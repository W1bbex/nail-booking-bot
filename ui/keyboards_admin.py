from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from core.config import settings
from core.models import build_block_fingerprint
from ui.formatters import clip_text, format_money
from ui.icons import ICONS
from ui.keyboards_common import build_pagination_row

if TYPE_CHECKING:
    from core.models import BlockedInterval, Master, Service


def admin_cancel_confirmation_keyboard(booking_id: int, back_target: str = "today") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="Да, уверен — отменить",
                callback_data=f"admin_cancel:{booking_id}:{back_target}:confirm",
                style="danger",
            )
        ],
        [
            InlineKeyboardButton(
                text="Назад к записи",
                callback_data=f"admin_card:{booking_id}:{back_target}",
                style="primary",
            )
        ],
    ])


def admin_unblock_confirmation_keyboard(
    block_id: int,
    token: str | None = None,
) -> InlineKeyboardMarkup:
    confirm_cb = f"admin_unblock:{block_id}:{token}:confirm" if token else f"admin_unblock:{block_id}:confirm"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="Да, уверен — снять блокировку",
                callback_data=confirm_cb,
                style="danger",
            )
        ],
        [
            InlineKeyboardButton(
                text="Назад к блокировкам",
                callback_data="admin:unblock_list",
                style="primary",
            )
        ],
    ])


def admin_main_keyboard() -> InlineKeyboardMarkup:
    admin_webapp_url = f"{settings.public_url.rstrip('/')}/miniapp/?tab=admin"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Открыть админку (Mini App)",
                    web_app=WebAppInfo(url=admin_webapp_url),
                    style="success",
                    icon_custom_emoji_id=ICONS["admin"],
                )
            ],
            [
                InlineKeyboardButton(
                    text="Расписание на сегодня",
                    callback_data="admin:schedule_today",
                    style="primary",
                ),
                InlineKeyboardButton(
                    text="Расписание на завтра",
                    callback_data="admin:schedule_tomorrow",
                    style="primary",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="Заблокировать интервал",
                    callback_data="admin:block_prompt",
                    style="primary",
                ),
                InlineKeyboardButton(
                    text="Снять блокировку",
                    callback_data="admin:unblock_list",
                    style="primary",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="Прайс и услуги",
                    callback_data="admin:services",
                    style="primary",
                ),
                InlineKeyboardButton(
                    text="+ Записать клиента",
                    callback_data="admin:manual_book",
                    style="primary",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="Главное меню",
                    callback_data="nav:main",
                    style="primary",
                ),
            ],
        ]
    )


def admin_schedule_nav_keyboard(target_date: Any) -> InlineKeyboardMarkup:
    if isinstance(target_date, str):
        target_date = date.fromisoformat(target_date)
    prev_d = (target_date - timedelta(days=1)).isoformat()
    next_d = (target_date + timedelta(days=1)).isoformat()

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="‹ Пред. день",
                    callback_data=f"admin:schedule_date:{prev_d}",
                    style="primary",
                ),
                InlineKeyboardButton(
                    text=f"{target_date.strftime('%d.%m')}",
                    callback_data="admin:schedule_today",
                    style="primary",
                ),
                InlineKeyboardButton(
                    text="След. день ›",
                    callback_data=f"admin:schedule_date:{next_d}",
                    style="primary",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="Панель администратора",
                    callback_data="admin:menu",
                    style="primary",
                ),
                InlineKeyboardButton(
                    text="Главное меню",
                    callback_data="nav:main",
                    style="primary",
                ),
            ],
        ]
    )


def admin_booking_keyboard(
    booking_id: int,
    status: str,
    back_target: str = "today",
    client_telegram_id: int | None = None,
) -> InlineKeyboardMarkup:
    rows = []
    if status == "pending":
        rows.append([
            InlineKeyboardButton(
                text="Подтвердить запись",
                callback_data=f"admin_confirm:{booking_id}:{back_target}",
                style="success",
            ),
            InlineKeyboardButton(
                text="Отклонить",
                callback_data=f"admin_cancel:{booking_id}:{back_target}",
                style="danger",
            ),
        ])
    elif status == "confirmed":
        rows.append([
            InlineKeyboardButton(
                text="Визит завершён / Оплачено",
                callback_data=f"admin_complete:{booking_id}:{back_target}",
                style="success",
            )
        ])
        rows.append([
            InlineKeyboardButton(
                text="Отменить визит",
                callback_data=f"admin_cancel:{booking_id}:{back_target}",
                style="danger",
            )
        ])

    if status in ("pending", "confirmed", "awaiting_client_choice"):
        rows.append([
            InlineKeyboardButton(
                text="Переназначить мастера",
                callback_data=f"admin_reassign:{booking_id}:{back_target}",
                style="primary",
            )
        ])

    if client_telegram_id and client_telegram_id > 0:
        rows.append([
            InlineKeyboardButton(
                text="Написать клиенту в Telegram",
                url=f"tg://user?id={client_telegram_id}",
            )
        ])

    back_cb = (
        f"admin:schedule_date:{back_target}"
        if len(back_target) == 10 and "-" in back_target
        else ("admin:schedule_tomorrow" if back_target == "tomorrow" else "admin:schedule_today")
    )
    rows.append([
        InlineKeyboardButton(
            text="Назад к расписанию",
            callback_data=back_cb,
            style="primary",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_reassign_keyboard(
    booking_id: int, masters: Sequence[Master], back_target: str = "today"
) -> InlineKeyboardMarkup:
    rows = []
    for m in masters:
        rows.append([
            InlineKeyboardButton(
                text=f"{m.full_name} ({m.specialization})",
                callback_data=f"admin_assign:{booking_id}:{m.id}:{back_target}",
                style="primary",
            )
        ])
    rows.append([
        InlineKeyboardButton(
            text="Назад к записи",
            callback_data=f"admin_card:{booking_id}:{back_target}",
            style="primary",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_notification_keyboard(booking_id: int, client_telegram_id: int | None = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text="Подтвердить",
                callback_data=f"admin_confirm:{booking_id}:today",
                style="success",
            ),
            InlineKeyboardButton(
                text="Отклонить",
                callback_data=f"admin_cancel:{booking_id}:today",
                style="danger",
            ),
        ],
        [
            InlineKeyboardButton(
                text="Открыть карточку",
                callback_data=f"admin_card:{booking_id}:today",
                style="primary",
            )
        ],
    ]
    if client_telegram_id and client_telegram_id > 0:
        rows.append([
            InlineKeyboardButton(
                text="Написать клиенту",
                url=f"tg://user?id={client_telegram_id}",
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_unblock_list_keyboard(
    blocks: Sequence[BlockedInterval], page: int = 0, page_size: int = 8
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(blocks) + page_size - 1) // page_size)
    cur_page = max(0, min(page, total_pages - 1))
    chunk = blocks[cur_page * page_size : (cur_page + 1) * page_size]
    rows = []
    for blk in chunk:
        m_name = blk.master.full_name.split()[0] if (blk.master and blk.master.full_name and blk.master.full_name.split()) else "Мастер"
        date_str = blk.booking_date.strftime("%d.%m")
        time_str = f"{blk.start_time.strftime('%H:%M')}-{blk.end_time.strftime('%H:%M')}"
        token = build_block_fingerprint(blk)
        rows.append([
            InlineKeyboardButton(
                text=f"Снять #{blk.id}: {m_name} {date_str} {time_str}",
                callback_data=f"admin_unblock:{blk.id}:{token}",
                style="danger",
            )
        ])
    nav_row = build_pagination_row("admin:unblock_list", cur_page, len(blocks), page_size)
    if nav_row:
        rows.append(nav_row)
    rows.append([
        InlineKeyboardButton(
            text="Панель администратора",
            callback_data="admin:menu",
            style="primary",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_services_keyboard(
    services: Sequence[Service], page: int = 0, page_size: int = 8
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(services) + page_size - 1) // page_size)
    cur_page = max(0, min(page, total_pages - 1))
    chunk = services[cur_page * page_size : (cur_page + 1) * page_size]
    rows = []
    for s in chunk:
        status_icon = "✓" if s.is_active else "✗"
        rows.append([
            InlineKeyboardButton(
                text=f"{status_icon} {clip_text(s.name, 40)} — {format_money(s.price)}",
                callback_data=f"admin_srv:{s.id}",
                style="primary",
            )
        ])
    nav_row = build_pagination_row("admin:services", cur_page, len(services), page_size)
    if nav_row:
        rows.append(nav_row)
    rows.append([
        InlineKeyboardButton(
            text="Панель администратора",
            callback_data="admin:menu",
            style="primary",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_service_item_keyboard(service_id: int, is_active: bool) -> InlineKeyboardMarkup:
    toggle_text = "Скрыть из прайса" if is_active else "Активировать услугу"
    toggle_style = "danger" if is_active else "success"
    target_state = 0 if is_active else 1
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Изменить цену",
                    callback_data=f"admin_srv_price:{service_id}",
                    style="primary",
                )
            ],
            [
                InlineKeyboardButton(
                    text=toggle_text,
                    callback_data=f"admin_srv_toggle:{service_id}:{target_state}",
                    style=toggle_style,
                )
            ],
            [
                InlineKeyboardButton(
                    text="Назад к списку услуг",
                    callback_data="admin:services",
                    style="primary",
                )
            ],
        ]
    )


def admin_master_bind_approval_keyboard(
    master_id: int,
    candidate_telegram_id: int,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Подтвердить привязку",
                    callback_data=f"admin_mbind:{master_id}:{candidate_telegram_id}:approve",
                    style="success",
                ),
                InlineKeyboardButton(
                    text="Отклонить",
                    callback_data=f"admin_mbind:{master_id}:{candidate_telegram_id}:decline",
                    style="danger",
                ),
            ]
        ]
    )
