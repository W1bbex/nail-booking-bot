from __future__ import annotations

from typing import Any

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from core.booking_queries import list_client_bookings_by_telegram_id
from core.booking_reassign_service import client_accept_any_master
from core.booking_service import (
    cancel_booking,
    get_booking_with_relations,
    get_client_cancel_block_reason,
)
from core.catalog_service import get_all_services, get_master_by_telegram_id
from core.config import settings
from core.database import get_session
from core.exceptions import BookingConflictError
from core.logger import setup_logger
from core.master_binding_service import (
    MASTER_BIND_INVITE_PREFIX,
    bind_master_by_invite_token,
    find_pending_username_bind_candidate,
)
from core.models import build_booking_version_token
from handlers.telegram_utils import is_private_chat_event, parse_callback_int, safe_edit_text
from notifiers.booking_notifier import (
    notify_booking_cancelled,
    notify_client_accepted_any_master,
)
from notifiers.telegram_transport import notify_admins
from ui.dashboards import (
    about_dashboard,
    contact_dashboard,
    my_bookings_dashboard,
    notification_booking_cancelled,
    services_dashboard,
    start_dashboard,
)
from ui.formatters import escape, format_date
from ui.keyboards import (
    admin_master_bind_approval_keyboard,
    back_to_menu_keyboard,
    client_cancel_confirmation_keyboard,
    client_main_keyboard,
    client_my_bookings_keyboard,
)

logger = setup_logger("handlers.client")
client_router = Router(name="client")
client_router.message.filter(F.chat.type == "private")
client_router.callback_query.filter(F.message.chat.type == "private")


def _extract_start_arg(text: str | None) -> str:
    if not text:
        return ""
    parts = text.strip().split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


_MASTER_BIND_NOTIFY_COOLDOWN_SECONDS = 300.0
_master_bind_notify_timestamps: dict[tuple[int, int], float] = {}


def _should_send_master_bind_alert(master_id: int, user_id: int) -> bool:
    import time as _time

    now_mono = _time.monotonic()
    # Prune expired entries so the in-memory cooldown map stays bounded
    expired = [k for k, ts in _master_bind_notify_timestamps.items() if now_mono - ts >= _MASTER_BIND_NOTIFY_COOLDOWN_SECONDS]
    for key in expired:
        _master_bind_notify_timestamps.pop(key, None)
    pair = (master_id, user_id)
    last_sent = _master_bind_notify_timestamps.get(pair)
    if last_sent is not None and (now_mono - last_sent) < _MASTER_BIND_NOTIFY_COOLDOWN_SECONDS:
        return False
    _master_bind_notify_timestamps[pair] = now_mono
    return True


async def _build_start_text(
    user_id: int,
    username: str | None,
    *,
    start_arg: str = "",
    bot: Any = None,
) -> str:
    is_admin = settings.is_admin(user_id)
    bound_master = None
    bind_notice: str | None = None

    async with get_session() as session:
        if start_arg.startswith(MASTER_BIND_INVITE_PREFIX):
            raw_token = start_arg[len(MASTER_BIND_INVITE_PREFIX):]
            try:
                bound_master = await bind_master_by_invite_token(session, user_id, raw_token)
            except (ValueError, BookingConflictError) as err:
                bind_notice = f"<b>Привязка мастера не выполнена:</b> {escape(str(err))}"

        if bound_master is None:
            bound_master = await get_master_by_telegram_id(session, user_id)

        if bound_master is None and username and not start_arg:
            candidate = await find_pending_username_bind_candidate(session, user_id, username)
            if candidate is not None:
                clean_username = username.strip().lstrip("@")
                bind_notice = (
                    f"<b>Запрос на привязку профиля мастера «{escape(candidate.full_name)}»</b>\n"
                    "Запрос отправлен администраторам студии. Доступ откроется после подтверждения."
                )
                if bot is not None and _should_send_master_bind_alert(candidate.id, user_id):
                    admin_text = (
                        "<b>ЗАПРОС НА ПРИВЯЗКУ МАСТЕРА</b>\n\n"
                        f" ├ Профиль: <b>{escape(candidate.full_name)}</b> (#{candidate.id})\n"
                        f" ├ Username: @{escape(clean_username)}\n"
                        f" └ Telegram ID: <code>{user_id}</code>\n\n"
                        "Подтвердить привязку этого Telegram-аккаунта к расписанию мастера?"
                    )
                    await notify_admins(
                        bot,
                        admin_text,
                        reply_markup=admin_master_bind_approval_keyboard(candidate.id, user_id),
                    )

    if bound_master and is_admin:
        from ui.dashboards import master_start_dashboard
        return f"{start_dashboard(is_admin=True)}\n\n{master_start_dashboard(bound_master.full_name)}"
    if bound_master:
        from ui.dashboards import master_start_dashboard
        return master_start_dashboard(bound_master.full_name)
    base_text = start_dashboard(is_admin=is_admin)
    if bind_notice:
        return f"{bind_notice}\n\n{base_text}"
    return base_text


@client_router.message(CommandStart())
async def handle_start(message: Message, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    if not message.from_user:
        return
    is_admin = settings.is_admin(message.from_user.id)
    text = await _build_start_text(
        message.from_user.id,
        message.from_user.username,
        start_arg=_extract_start_arg(message.text),
        bot=message.bot,
    )
    kb = client_main_keyboard(is_admin=is_admin)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@client_router.message(Command("book"))
async def handle_cmd_book(message: Message, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    if not message.from_user:
        return
    is_admin = settings.is_admin(message.from_user.id)
    text = (
        "<b>ОНЛАЙН-ЗАПИСЬ В NAIL ATELIER</b>\n\n"
        "Нажмите кнопку ниже, чтобы запустить интерактивное приложение записи:\n"
        " ├ Выберите услугу и мастера\n"
        " ├ Подберите удобный день и свободный слот\n"
        " └ Подтвердите запись в один клик"
    )
    kb = client_main_keyboard(is_admin=is_admin)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@client_router.message(Command("bookings"))
async def handle_cmd_bookings(message: Message, state: FSMContext | None = None) -> None:
    if not is_private_chat_event(message):
        return
    if state is not None:
        await state.clear()
    if not message.from_user:
        return
    async with get_session() as session:
        bookings = await list_client_bookings_by_telegram_id(session, message.from_user.id)

    text = my_bookings_dashboard(bookings)
    kb = client_my_bookings_keyboard(bookings)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@client_router.message(Command("services"))
async def handle_cmd_services(message: Message, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    async with get_session() as session:
        services = await get_all_services(session, include_inactive=False, order_by_price=True)

    text = services_dashboard(services)
    kb = back_to_menu_keyboard()
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@client_router.message(Command("about"))
async def handle_cmd_about(message: Message, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    text = about_dashboard()
    kb = back_to_menu_keyboard()
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@client_router.message(Command("contact"))
async def handle_cmd_contact(message: Message, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    text = contact_dashboard()
    kb = back_to_menu_keyboard()
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


# --- Callbacks ---

@client_router.callback_query(F.data == "nav:main")
async def cb_main_menu(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    is_admin = settings.is_admin(call.from_user.id)
    text = await _build_start_text(
        call.from_user.id,
        call.from_user.username if call.from_user else None,
    )
    kb = client_main_keyboard(is_admin=is_admin)
    await safe_edit_text(call.message, text, reply_markup=kb)
    await call.answer()


@client_router.callback_query(F.data == "nav:my_bookings")
async def cb_my_bookings(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if not is_private_chat_event(call):
        await call.answer("Доступно только в личном чате", show_alert=True)
        return
    if state is not None:
        await state.clear()
    async with get_session() as session:
        bookings = await list_client_bookings_by_telegram_id(session, call.from_user.id)

    text = my_bookings_dashboard(bookings)
    kb = client_my_bookings_keyboard(bookings)
    await safe_edit_text(call.message, text, reply_markup=kb)
    await call.answer()


@client_router.callback_query(F.data == "nav:services")
async def cb_services(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    async with get_session() as session:
        services = await get_all_services(session, include_inactive=False, order_by_price=True)

    text = services_dashboard(services)
    kb = back_to_menu_keyboard()
    await safe_edit_text(call.message, text, reply_markup=kb)
    await call.answer()


@client_router.callback_query(F.data == "nav:about")
async def cb_about(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    text = about_dashboard()
    kb = back_to_menu_keyboard()
    await safe_edit_text(call.message, text, reply_markup=kb)
    await call.answer()


@client_router.callback_query(F.data == "nav:contact")
async def cb_contact(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    text = contact_dashboard()
    kb = back_to_menu_keyboard()
    await safe_edit_text(call.message, text, reply_markup=kb)
    await call.answer()


@client_router.callback_query(F.data.regexp(r"^client_cancel:\d+(?::[0-9a-f]{10})?$"))
async def cb_client_cancel(call: CallbackQuery) -> None:
    if not call.data or not call.from_user:
        return
    parts = call.data.split(":")
    booking_id = parse_callback_int(parts[1])
    expected_version = parts[2] if len(parts) > 2 else None
    if booking_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    async with get_session() as session:
        booking = await get_booking_with_relations(session, booking_id)
    if not booking:
        await call.answer("Запись не найдена", show_alert=True)
        return
    if not booking.client_user or booking.client_user.telegram_id != call.from_user.id:
        await call.answer("Вы можете отменять только свои собственные записи", show_alert=True)
        return
    current_version = build_booking_version_token(booking)
    if expected_version is not None and expected_version != current_version:
        await call.answer(
            "Параметры записи изменились — откройте «Мои записи» заново", show_alert=True
        )
        return
    block_reason = get_client_cancel_block_reason(booking)
    if block_reason is not None:
        await call.answer(block_reason[:180], show_alert=True)
        return
    await safe_edit_text(
        call.message,
        (
            f"<b>Отменить запись #{booking_id}</b> "
            f"({format_date(booking.booking_date)} в {booking.start_time:%H:%M})?\n\n"
            "Действие освободит выбранное время для других клиентов."
        ),
        reply_markup=client_cancel_confirmation_keyboard(booking_id, current_version),
    )
    await call.answer()


@client_router.callback_query(F.data.regexp(r"^client_cancel:\d+(?::[0-9a-f]{10})?:confirm$"))
async def cb_client_cancel_confirm(call: CallbackQuery) -> None:
    if not call.data:
        return
    parts = call.data.split(":")
    booking_id = parse_callback_int(parts[1])
    expected_version = parts[2] if len(parts) == 4 else None
    if booking_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    if expected_version is None:
        await call.answer(
            "Кнопка подтверждения устарела. Откройте «Мои записи» заново.",
            show_alert=True,
        )
        return
    async with get_session() as session:
        try:
            result = await cancel_booking(
                session=session,
                booking_id=booking_id,
                actor_telegram_id=call.from_user.id,
                is_admin_action=False,
                expected_version=expected_version,
                outbox_payload={
                    "actor_role": "client",
                    "alert_admins": True,
                    "alert_client": False,
                    "sync_cards": True,
                },
            )
            booking = result.booking

            if call.bot:
                await notify_booking_cancelled(
                    session,
                    call.bot,
                    booking,
                    actor_role="client",
                    alert_admins=True,
                    alert_client=False,
                    outbox_id=result.outbox_id,
                )

            text = (
                f"<b>Запись #{booking.id} успешно отменена</b>\n\n"
                f"{notification_booking_cancelled(booking, 'client')}"
            )
            kb = back_to_menu_keyboard()
            await safe_edit_text(call.message, text, reply_markup=kb)
            await call.answer("Запись отменена")
        except PermissionError as perm_err:
            await call.answer(str(perm_err)[:180], show_alert=True)
        except (ValueError, LookupError, BookingConflictError) as val_err:
            if "уже была отменена" in str(val_err).lower():
                await call.answer("Запись уже отменена")
                await safe_edit_text(
                    call.message,
                    f"<b>Запись #{booking_id} уже была отменена ранее.</b>",
                    reply_markup=back_to_menu_keyboard(),
                )
                return
            await call.answer(str(val_err)[:180], show_alert=True)
        except Exception as e:
            logger.error(f"Error in cb_client_cancel_confirm: {e}", exc_info=True)
            await call.answer("Не удалось отменить запись. Попробуйте позже.", show_alert=True)


@client_router.callback_query(F.data.startswith("client_accept_any:"))
async def cb_client_accept_any(call: CallbackQuery) -> None:
    if not call.data:
        return
    parts = call.data.split(":")
    booking_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    expected_version = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None
    if booking_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    async with get_session() as session:
        try:
            if expected_version is not None:
                from core.booking_guards import get_booking_with_relations
                from core.models import build_booking_version_token

                current_booking = await get_booking_with_relations(session, booking_id)
                if current_booking is not None and build_booking_version_token(current_booking) != expected_version:
                    await call.answer("Карточка устарела — запись была изменена.", show_alert=True)
                    return
            result = await client_accept_any_master(session, booking_id, call.from_user.id)
            booking = result.booking
            if not result.ok or not booking:
                await call.answer(result.message[:180], show_alert=True)
                if result.stale_card:
                    await safe_edit_text(
                        call.message,
                        f"<b>Заявка #{booking_id}</b>\n\n{escape(result.message)}",
                        reply_markup=back_to_menu_keyboard(),
                    )
                return
            if call.bot:
                await notify_client_accepted_any_master(
                    session,
                    call.bot,
                    booking,
                    outbox_id=result.outbox_id,
                )
            await safe_edit_text(
                call.message,
                f"<b>Заявка #{booking.id}</b>\n\n"
                f"Мы ищем для вас свободного мастера. Как только мастер подтвердит визит, вам придёт уведомление!",
                reply_markup=back_to_menu_keyboard(),
            )
            await call.answer("Ищем свободного мастера...")
        except Exception as e:
            logger.error(f"Error in cb_client_accept_any: {e}", exc_info=True)
            await call.answer("Не удалось запустить поиск мастера. Попробуйте позже.", show_alert=True)

