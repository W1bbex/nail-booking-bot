"""Pure keyboard builders and input/state parsers for the admin manual booking wizard."""

from __future__ import annotations

import re
from datetime import date, time, timedelta
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from ui.formatters import format_money, format_short_weekday_date
from ui.keyboards import build_pagination_row


def build_manual_masters_keyboard(masters: list[Any]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="✦ Любой свободный мастер", callback_data="admin_mb_m:0", style="primary")]
    ]
    for master in masters:
        rows.append([
            InlineKeyboardButton(
                text=f"{master.full_name} ({master.specialization})",
                callback_data=f"admin_mb_m:{master.id}",
                style="primary",
            )
        ])
    rows.append([InlineKeyboardButton(text="Панель администратора", callback_data="admin:menu", style="primary")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_manual_services_keyboard(master_id: int, services: list[Any]) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=f"{srv.name} ({format_money(srv.price)})",
                callback_data=f"admin_mb_s:{master_id}:{srv.id}",
                style="primary",
            )
        ]
        for srv in services
    ]
    rows.append([InlineKeyboardButton(text="Назад", callback_data="admin:manual_book", style="primary")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_manual_dates_keyboard(
    master_id: int,
    service_id: int,
    today: date,
    horizon_days: int,
    raw_page: int,
) -> InlineKeyboardMarkup:
    dates = [today + timedelta(days=offset) for offset in range(max(0, horizon_days) + 1)]
    page_size = 15
    total_pages = max(1, (len(dates) + page_size - 1) // page_size)
    cur_page = max(0, min(raw_page, total_pages - 1))
    page_dates = dates[cur_page * page_size : (cur_page + 1) * page_size]

    rows = [
        [
            InlineKeyboardButton(
                text=format_short_weekday_date(d),
                callback_data=f"admin_mb_d:{master_id}:{service_id}:{d.isoformat()}",
                style="primary",
            )
            for d in page_dates[i : i + 3]
        ]
        for i in range(0, len(page_dates), 3)
    ]
    nav_row = build_pagination_row(f"admin_mb_s:{master_id}:{service_id}", cur_page, len(dates), page_size)
    if nav_row:
        rows.append(nav_row)
    rows.append([InlineKeyboardButton(text="Назад", callback_data=f"admin_mb_m:{master_id}", style="primary")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_manual_slots_keyboard(
    master_id: int,
    service_id: int,
    target_date: date,
    slots: list[dict[str, Any]],
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    chunk: list[InlineKeyboardButton] = []
    for slot in slots:
        st = slot["start_time"]
        chunk.append(
            InlineKeyboardButton(
                text=st,
                callback_data=f"admin_mb_t:{master_id}:{service_id}:{target_date.isoformat()}:{st.replace(':', '')}",
                style="primary",
            )
        )
        if len(chunk) == 3:
            rows.append(chunk)
            chunk = []
    if chunk:
        rows.append(chunk)
    rows.append([
        InlineKeyboardButton(text="Назад к датам", callback_data=f"admin_mb_s:{master_id}:{service_id}", style="primary")
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def is_mismatched_prompt_reply(message: Message, prompt_msg_id: object) -> bool:
    reply_msg = getattr(message, "reply_to_message", None)
    reply_msg_id = getattr(reply_msg, "message_id", None)
    return (
        isinstance(prompt_msg_id, int)
        and isinstance(reply_msg_id, int)
        and reply_msg_id != prompt_msg_id
    )


def parse_manual_client_contact(text: str) -> tuple[str, str]:
    """Parse manual client name and phone number, tolerating spaces inside phone numbers."""
    if re.fullmatch(r"[\d\s+\-()]+", text):
        return "Клиент студии", text
    match = re.match(r"^(.*?)\s+([+\d][\d\s\-()]{4,})$", text)
    if match and match.group(1).strip():
        return match.group(1).strip(), match.group(2).strip()
    parts = text.split(maxsplit=1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return "Клиент студии", text


def extract_manual_booking_state(
    data: dict[str, Any],
) -> tuple[int, int, date, time, float | None, int | None] | None:
    master_id = data.get("master_id")
    service_id = data.get("service_id")
    raw_date = data.get("date")
    raw_time = data.get("time")
    if master_id is None or service_id is None or not raw_date or not raw_time:
        return None
    b_date = date.fromisoformat(str(raw_date))
    st_p = [int(x) for x in str(raw_time).split(":")]
    b_time = time(st_p[0], st_p[1])
    return (
        int(master_id),
        int(service_id),
        b_date,
        b_time,
        data.get("expected_price"),
        data.get("expected_duration_minutes"),
    )
