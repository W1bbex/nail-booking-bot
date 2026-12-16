"""
Admin manual booking FSM router.
Handles multi-step wizard for administrators recording manual client bookings
(master selection, service selection, date picker, slot grid, and client contact input).
"""
import re
from datetime import date, time, timedelta
from typing import Optional

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_service import (
    BookingOptions,
    BookingRequest,
    create_booking_from_request,
    get_booking_with_relations,
    resolve_manual_client_telegram_id,
)
from core.catalog_service import (
    get_all_masters,
    get_all_services,
    get_master_by_id,
    get_service_by_id,
)
from core.config import get_salon_now, settings
from core.database import get_session
from core.exceptions import BookingConflictError
from core.logger import setup_logger
from core.security import normalize_phone
from core.slot_service import get_available_slots
from handlers.telegram_utils import parse_callback_int, safe_edit_text
from notifiers.booking_notifier import notify_manual_booking_created
from ui.dashboards import admin_booking_card
from ui.formatters import escape, format_date, format_money, format_short_weekday_date
from ui.keyboards import admin_booking_keyboard, admin_main_keyboard, build_pagination_row

logger = setup_logger("handlers.admin_manual_booking")
admin_manual_booking_router = Router(name="admin_manual_booking")


class AdminManualBookingStates(StatesGroup):
    waiting_manual_client_info = State()


def check_admin(user_id: int) -> bool:
    return settings.is_admin(user_id)


@admin_manual_booking_router.message(Command("manual_book"))
@admin_manual_booking_router.callback_query(F.data == "admin:manual_book")
async def handle_manual_book_start(event: Message | CallbackQuery, state: FSMContext) -> None:
    if not event.from_user:
        return
    user_id = event.from_user.id
    if not check_admin(user_id):
        if isinstance(event, CallbackQuery):
            await event.answer("Доступ ограничен", show_alert=True)
        else:
            await event.answer("Доступ ограничен.")
        return

    await state.clear()
    if isinstance(event, CallbackQuery):
        await event.answer()

    async with get_session() as session:
        masters = await get_all_masters(session, include_inactive=False)

    rows = [
        [InlineKeyboardButton(text="✦ Любой свободный мастер", callback_data="admin_mb_m:0", style="primary")]
    ]
    for m in masters:
        rows.append([
            InlineKeyboardButton(text=f"{m.full_name} ({m.specialization})", callback_data=f"admin_mb_m:{m.id}", style="primary")
        ])
    rows.append([InlineKeyboardButton(text="Панель администратора", callback_data="admin:menu", style="primary")])

    text = (
        "<b>РУЧНАЯ ЗАПИСЬ КЛИЕНТА (Шаг 1 из 5)</b>\n\n"
        "Выберите мастера для визита:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    if isinstance(event, CallbackQuery):
        await safe_edit_text(event.message, text, reply_markup=kb)
    else:
        await event.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_manual_booking_router.callback_query(F.data.startswith("admin_mb_m:"))
async def cb_manual_book_master(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    master_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if master_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    await call.answer()

    async with get_session() as session:
        services = await get_all_services(session, include_inactive=False, order_by_price=True)

    rows = []
    for s in services:
        rows.append([
            InlineKeyboardButton(
                text=f"{s.name} ({format_money(s.price)})",
                callback_data=f"admin_mb_s:{master_id}:{s.id}",
                style="primary",
            )
        ])
    rows.append([InlineKeyboardButton(text="Назад", callback_data="admin:manual_book", style="primary")])

    text = (
        "<b>РУЧНАЯ ЗАПИСЬ КЛИЕНТА (Шаг 2 из 5)</b>\n\n"
        "Выберите услугу из каталога:"
    )
    await safe_edit_text(call.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@admin_manual_booking_router.callback_query(F.data.startswith("admin_mb_s:"))
async def cb_manual_book_service(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    master_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    service_id = parse_callback_int(parts[2]) if len(parts) > 2 else None
    raw_page = parse_callback_int(parts[3]) if len(parts) > 3 else 0
    if master_id is None or service_id is None or raw_page is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    await call.answer()

    today = get_salon_now().date()
    horizon_days = max(0, int(settings.booking.get("horizon_days", 14)))
    dates = [today + timedelta(days=offset) for offset in range(horizon_days + 1)]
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
    text = (
        "<b>РУЧНАЯ ЗАПИСЬ КЛИЕНТА (Шаг 3 из 5)</b>\n\n"
        "Выберите дату визита:"
    )
    await safe_edit_text(call.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@admin_manual_booking_router.callback_query(F.data.startswith("admin_mb_d:"))
async def cb_manual_book_date(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    master_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    service_id = parse_callback_int(parts[2]) if len(parts) > 2 else None
    if master_id is None or service_id is None or len(parts) < 4:
        await call.answer("Некорректные данные", show_alert=True)
        return
    try:
        target_date = date.fromisoformat(parts[3])
    except ValueError:
        await call.answer("Некорректная дата", show_alert=True)
        return
    await call.answer()

    async with get_session() as session:
        slots = await get_available_slots(
            session=session,
            master_id=master_id,
            service_id=service_id,
            target_date=target_date,
            ignore_lead_time=True,
        )

    if not slots:
        text = (
            f"<b>НЕТ СВОБОДНЫХ ОКОН</b>\n\n"
            f"На {format_date(target_date)} нет свободных интервалов нужной длительности.\n"
            "Пожалуйста, выберите другую дату или мастера."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Выбрать другую дату", callback_data=f"admin_mb_s:{master_id}:{service_id}", style="primary")]
        ])
        await safe_edit_text(call.message, text, reply_markup=kb)
        return

    # Build slot buttons grid (3 per row to prevent text clipping on mobile)
    rows = []
    chunk = []
    for s in slots:
        st = s["start_time"]
        chunk.append(
            InlineKeyboardButton(text=st, callback_data=f"admin_mb_t:{master_id}:{service_id}:{target_date.isoformat()}:{st.replace(':', '')}", style="primary")
        )
        if len(chunk) == 3:
            rows.append(chunk)
            chunk = []
    if chunk:
        rows.append(chunk)

    rows.append([InlineKeyboardButton(text="Назад к датам", callback_data=f"admin_mb_s:{master_id}:{service_id}", style="primary")])

    text = (
        f"<b>РУЧНАЯ ЗАПИСЬ (Шаг 4 из 5: Выбор времени)</b>\n\n"
        f"Дата: <b>{format_date(target_date)}</b>\n"
        "Выберите удобное время визита:"
    )
    await safe_edit_text(call.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@admin_manual_booking_router.callback_query(F.data.startswith("admin_mb_t:"))
async def cb_manual_book_time(call: CallbackQuery, state: FSMContext) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    master_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    service_id = parse_callback_int(parts[2]) if len(parts) > 2 else None
    if master_id is None or service_id is None or len(parts) < 5 or len(parts[4]) != 4:
        await call.answer("Некорректные данные", show_alert=True)
        return
    try:
        date.fromisoformat(parts[3])
        time(int(parts[4][:2]), int(parts[4][2:]))
    except ValueError:
        await call.answer("Некорректные дата или время", show_alert=True)
        return
    target_date_str = parts[3]
    slot_time = f"{parts[4][:2]}:{parts[4][2:]}"

    async with get_session() as session:
        srv = await get_service_by_id(session, service_id)
        if not srv:
            await call.answer("Услуга не найдена", show_alert=True)
            return
        m_name = "Любой свободный"
        if master_id:
            m = await get_master_by_id(session, master_id)
            if m:
                m_name = m.full_name

    text = (
        "<b>ВВЕДИТЕ ДАННЫЕ КЛИЕНТА (Шаг 5 из 5)</b>\n\n"
        f" ├ <b>Услуга:</b> {escape(srv.name)} ({srv.duration_minutes} мин · {format_money(srv.price)})\n"
        f" ├ <b>Мастер:</b> {escape(m_name)}\n"
        f" └ <b>Дата и время:</b> {target_date_str} в {slot_time}\n\n"
        "Отправьте имя и телефон клиента в чат:\n"
        "<i>Пример:</i> <code>Анна +79991234567</code>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отмена", callback_data="admin:menu", style="primary")]
    ])
    edited = await safe_edit_text(call.message, text, reply_markup=kb)
    if not edited:
        await call.answer("Не удалось открыть форму ввода клиента. Попробуйте снова.", show_alert=True)
        return

    await call.answer()
    prompt_msg_id = getattr(call.message, "message_id", None)
    await state.set_state(AdminManualBookingStates.waiting_manual_client_info)
    await state.update_data(
        master_id=master_id,
        service_id=service_id,
        date=target_date_str,
        time=slot_time,
        expected_price=float(srv.price),
        expected_duration_minutes=int(srv.duration_minutes),
        prompt_message_id=prompt_msg_id if isinstance(prompt_msg_id, int) else None,
    )


def _is_mismatched_prompt_reply(message: Message, prompt_msg_id: object) -> bool:
    reply_msg = getattr(message, "reply_to_message", None)
    reply_msg_id = getattr(reply_msg, "message_id", None)
    return (
        isinstance(prompt_msg_id, int)
        and isinstance(reply_msg_id, int)
        and reply_msg_id != prompt_msg_id
    )


def _parse_manual_client_contact(text: str) -> tuple[str, str]:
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


def _extract_manual_booking_state(
    data: dict,
) -> Optional[tuple[int, int, date, time, Optional[float], Optional[int]]]:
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


async def _reply_manual_booking_conflict(
    message: Message,
    session: AsyncSession,
    master_id: int,
    service_id: int,
    conflict_err: BookingConflictError,
) -> None:
    srv_cur = await get_service_by_id(session, service_id)
    offer_hint = (
        f"\nАктуальные условия: {escape(srv_cur.name)} — "
        f"{srv_cur.duration_minutes} мин, {format_money(srv_cur.price)}."
        if srv_cur is not None
        else ""
    )
    retry_kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="Выбрать время заново",
                callback_data=f"admin_mb_s:{master_id}:{service_id}",
                style="primary",
            )
        ],
        [InlineKeyboardButton(text="В панель", callback_data="admin:menu", style="primary")],
    ])
    await message.answer(
        f"Не удалось создать запись: {escape(str(conflict_err))}{offer_hint}",
        reply_markup=retry_kb,
        parse_mode="HTML",
    )


async def _submit_manual_booking(
    message: Message,
    state: FSMContext,
    *,
    admin_user_id: int,
    name: str,
    clean_phone: str,
    master_id: int,
    service_id: int,
    b_date: date,
    b_time: time,
    expected_price: Optional[float],
    expected_duration_minutes: Optional[int],
) -> None:
    async with get_session() as session:
        try:
            effective_phone = normalize_phone(clean_phone) or clean_phone
            target_tg_id = await resolve_manual_client_telegram_id(session, effective_phone)

            result = await create_booking_from_request(
                session,
                BookingRequest(
                    client_telegram_id=target_tg_id,
                    client_name=name,
                    client_phone=effective_phone,
                    master_id=master_id,
                    service_id=service_id,
                    booking_date=b_date,
                    start_time=b_time,
                    comment="Создано администратором вручную",
                    expected_price=expected_price,
                    expected_duration_minutes=expected_duration_minutes,
                ),
                BookingOptions(
                    ignore_lead_time=True,
                    outbox_event_type="manual_booking_created",
                    auto_confirm=True,
                    actor_admin_id=admin_user_id,
                ),
            )
            booking = result.booking
            outbox_id = result.outbox_id
            await state.clear()

            full_booking = await get_booking_with_relations(session, booking.id) or booking

            if message.bot:
                await notify_manual_booking_created(
                    session,
                    message.bot,
                    full_booking,
                    actor_admin_id=admin_user_id,
                    outbox_id=outbox_id,
                )

            card = admin_booking_card(full_booking)
            kb = admin_booking_keyboard(
                full_booking.id,
                full_booking.status,
                client_telegram_id=full_booking.client_user.telegram_id if full_booking.client_user else None,
            )
            await message.answer(
                f"<b>Клиент успешно записан! Запись #{full_booking.id} подтверждена.</b>\n\n{card}",
                reply_markup=kb,
                parse_mode="HTML",
            )
        except BookingConflictError as conflict_err:
            await state.clear()
            await _reply_manual_booking_conflict(message, session, master_id, service_id, conflict_err)
        except (ValueError, LookupError) as e:
            await state.clear()
            await message.answer(
                f"Не удалось создать запись: {escape(str(e))}",
                reply_markup=admin_main_keyboard(),
                parse_mode="HTML",
            )
        except Exception as e:
            logger.error(f"Error in handle_input_manual_client_info: {e}", exc_info=True)
            await state.clear()
            await message.answer(
                "Произошла внутренняя ошибка при создании записи. Попробуйте позже.",
                reply_markup=admin_main_keyboard(),
            )


@admin_manual_booking_router.message(
    StateFilter(AdminManualBookingStates.waiting_manual_client_info),
    F.text,
    ~F.text.startswith("/"),
)
async def handle_input_manual_client_info(message: Message, state: FSMContext) -> None:
    if not message.from_user or not check_admin(message.from_user.id):
        await state.clear()
        return
    if not message.text:
        return

    data = await state.get_data()
    if _is_mismatched_prompt_reply(message, data.get("prompt_message_id")):
        await message.answer(
            "Вы ответили на другой запрос. Отправьте данные в ответ на актуальный шаг ручной записи."
        )
        return

    name, phone = _parse_manual_client_contact(message.text.strip())
    clean_phone = re.sub(r"[^\d+]", "", phone)
    if len(clean_phone) < 6:
        cancel_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Отмена", callback_data="admin:menu", style="primary")]
        ])
        await message.answer(
            "Пожалуйста, укажите имя и контактный телефон (например: <code>Елена +79991112233</code>):",
            reply_markup=cancel_kb,
            parse_mode="HTML",
        )
        return

    extracted = _extract_manual_booking_state(data)
    if extracted is None:
        await state.clear()
        await message.answer(
            "Сессия ручной записи истекла. Пожалуйста, начните оформление заново.",
            reply_markup=admin_main_keyboard(),
        )
        return

    master_id, service_id, b_date, b_time, expected_price, expected_duration_minutes = extracted
    await _submit_manual_booking(
        message,
        state,
        admin_user_id=message.from_user.id,
        name=name,
        clean_phone=clean_phone,
        master_id=master_id,
        service_id=service_id,
        b_date=b_date,
        b_time=b_time,
        expected_price=expected_price,
        expected_duration_minutes=expected_duration_minutes,
    )
