from typing import Any, List, Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from core.config import settings
from core.models import build_booking_version_token
from core.schedule_service import build_block_fingerprint
from ui.formatters import format_money
from ui.icons import ICONS


def client_main_keyboard(is_admin: bool = False, webapp_url: Optional[str] = None) -> InlineKeyboardMarkup:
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


def client_my_bookings_keyboard(bookings: list) -> InlineKeyboardMarkup:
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
    version_token: Optional[str] = None,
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


def master_decline_confirmation_keyboard(
    booking_id: int,
    version_token: Optional[str] = None,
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


def admin_unblock_confirmation_keyboard(
    block_id: int,
    token: Optional[str] = None,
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
    from datetime import date, timedelta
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
    client_telegram_id: Optional[int] = None,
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


def admin_reassign_keyboard(booking_id: int, masters: list, back_target: str = "today") -> InlineKeyboardMarkup:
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


def admin_notification_keyboard(booking_id: int, client_telegram_id: Optional[int] = None) -> InlineKeyboardMarkup:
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
    version_token: Optional[str] = None,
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


def client_reassign_choice_keyboard(booking_id: int, webapp_url: Optional[str] = None) -> InlineKeyboardMarkup:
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


def _build_pagination_row(
    prefix: str, page: int, total_items: int, page_size: int
) -> List[InlineKeyboardButton]:
    total_pages = max(1, (total_items + page_size - 1) // page_size)
    if total_pages <= 1:
        return []
    cur_page = max(0, min(page, total_pages - 1))
    nav_row: List[InlineKeyboardButton] = []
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


def admin_unblock_list_keyboard(
    blocks: list, page: int = 0, page_size: int = 20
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
    nav_row = _build_pagination_row("admin:unblock_list", cur_page, len(blocks), page_size)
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
    services: list, page: int = 0, page_size: int = 20
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(services) + page_size - 1) // page_size)
    cur_page = max(0, min(page, total_pages - 1))
    chunk = services[cur_page * page_size : (cur_page + 1) * page_size]
    rows = []
    for s in chunk:
        status_icon = "✓" if s.is_active else "✗"
        rows.append([
            InlineKeyboardButton(
                text=f"{status_icon} {s.name} — {format_money(s.price)}",
                callback_data=f"admin_srv:{s.id}",
                style="primary",
            )
        ])
    nav_row = _build_pagination_row("admin:services", cur_page, len(services), page_size)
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

