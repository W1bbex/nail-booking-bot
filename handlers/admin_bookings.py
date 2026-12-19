"""Admin handlers for booking cards, confirmation, reassignment, cancellation, and completion."""

from __future__ import annotations

import re
import sys
from typing import Any

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from core.booking_assignment_service import admin_reassign_booking
from core.booking_service import (
    cancel_booking,
    complete_booking,
    confirm_booking,
    get_booking_with_relations,
)
from core.catalog_service import get_all_masters
from core.config import settings
from core.database import get_session
from core.logger import setup_logger
from handlers.telegram_utils import (
    is_private_chat_event,
    message_sync_skip_keys,
    parse_callback_int,
    safe_edit_text,
)
from notifiers.booking_notifier import (
    notify_booking_cancelled,
    notify_booking_completed,
    notify_booking_confirmed,
    notify_booking_reassigned,
)
from ui.dashboards import admin_booking_card
from ui.formatters import escape
from ui.keyboards import (
    admin_booking_keyboard,
    admin_cancel_confirmation_keyboard,
    admin_main_keyboard,
    admin_reassign_keyboard,
)

logger = setup_logger("handlers.admin")
admin_bookings_router = Router(name="admin_bookings")

_DEFAULT_GET_SESSION = get_session


def _open_session() -> Any:
    """Resolve get_session while honoring monkeypatches applied to handlers.admin."""
    facade = sys.modules.get("handlers.admin")
    if facade is not None:
        facade_get_session = getattr(facade, "get_session", _DEFAULT_GET_SESSION)
        if facade_get_session is not _DEFAULT_GET_SESSION:
            return facade_get_session()
    return get_session()


def check_admin(user_id: int) -> bool:
    return settings.is_admin(user_id)


@admin_bookings_router.message(F.text.regexp(r"^/booking_(\d+)(?:@\w+)?$"))
async def handle_booking_id_cmd(message: Message, state: FSMContext | None = None) -> None:
    if not is_private_chat_event(message):
        return
    if not message.from_user or not check_admin(message.from_user.id):
        await message.answer("Доступ ограничен.")
        return
    if not message.text:
        return
    if state is not None:
        await state.clear()

    m = re.match(r"^/booking_(\d+)(?:@\w+)?$", message.text.strip())
    if not m:
        return
    booking_id = int(m.group(1))

    async with _open_session() as session:
        b = await get_booking_with_relations(session, booking_id)

    if not b:
        await message.answer(f"Запись #{booking_id} не найдена.")
        return

    text = admin_booking_card(b)
    kb = admin_booking_keyboard(
        b.id,
        b.status,
        client_telegram_id=b.client_user.telegram_id if b.client_user else None,
    )
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_bookings_router.callback_query(F.data.startswith("admin_card:"))
async def cb_admin_card(call: CallbackQuery) -> None:
    if not is_private_chat_event(call):
        await call.answer("Доступно только в личном чате", show_alert=True)
        return
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return

    parts = call.data.split(":")
    booking_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if booking_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    back_target = parts[2] if len(parts) > 2 else "today"
    async with _open_session() as session:
        b = await get_booking_with_relations(session, booking_id)

    if not b:
        await call.answer("Запись не найдена", show_alert=True)
        return

    await call.answer()

    text = admin_booking_card(b)
    kb = admin_booking_keyboard(
        b.id,
        b.status,
        back_target=back_target,
        client_telegram_id=b.client_user.telegram_id if b.client_user else None,
    )
    await safe_edit_text(call.message, text, reply_markup=kb)


@admin_bookings_router.callback_query(F.data.startswith("admin_confirm:"))
async def cb_admin_confirm(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return

    parts = call.data.split(":")
    booking_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if booking_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    back_target = parts[2] if len(parts) > 2 else "today"
    async with _open_session() as session:
        try:
            result = await confirm_booking(session, booking_id, call.from_user.id)
            booking = result.booking
            just_confirmed = result.changed

            text = (
                f"<b>Заявка #{booking.id} подтверждена!</b>\n\n"
                f"{admin_booking_card(booking)}"
            )
            kb = admin_booking_keyboard(
                booking.id,
                booking.status,
                back_target=back_target,
                client_telegram_id=booking.client_user.telegram_id if booking.client_user else None,
            )
            edited = await safe_edit_text(call.message, text, reply_markup=kb)
            if call.bot and just_confirmed:
                await notify_booking_confirmed(
                    session,
                    call.bot,
                    booking,
                    sync_cards=True,
                    outbox_id=result.outbox_id,
                    skip_keys=message_sync_skip_keys(call.message) if edited else None,
                )
            await call.answer(
                "Запись подтверждена" if just_confirmed else "Запись уже была подтверждена",
                show_alert=False,
            )
        except (ValueError, LookupError) as e:
            await call.answer(str(e)[:180], show_alert=True)
            current = await get_booking_with_relations(session, booking_id)
            if current is not None:
                kb = admin_booking_keyboard(
                    current.id,
                    current.status,
                    back_target=back_target,
                    client_telegram_id=current.client_user.telegram_id if current.client_user else None,
                )
                await safe_edit_text(call.message, admin_booking_card(current), reply_markup=kb)
            else:
                await safe_edit_text(
                    call.message,
                    f"<b>Запись #{booking_id} не найдена.</b>",
                    reply_markup=admin_main_keyboard(),
                )
        except Exception as e:
            logger.error(f"Error in cb_admin_confirm for booking #{booking_id}: {e}", exc_info=True)
            await call.answer("Не удалось подтвердить запись. Попробуйте позже.", show_alert=True)


@admin_bookings_router.callback_query(F.data.startswith("admin_reassign:"))
async def cb_admin_reassign_select(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    booking_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if booking_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    back_target = parts[2] if len(parts) > 2 else "today"

    async with _open_session() as session:
        masters = await get_all_masters(session, include_inactive=False)

    kb = admin_reassign_keyboard(booking_id, masters, back_target)
    text = f"<b>Переназначение записи #{booking_id}</b>\n\nВыберите мастера из списка:"
    await safe_edit_text(call.message, text, reply_markup=kb)
    await call.answer()


@admin_bookings_router.callback_query(F.data.startswith("admin_assign:"))
async def cb_admin_assign(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    booking_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    new_master_id = parse_callback_int(parts[2]) if len(parts) > 2 else None
    if booking_id is None or new_master_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    back_target = parts[3] if len(parts) > 3 else "today"
    async with _open_session() as session:
        try:
            result = await admin_reassign_booking(session, booking_id, new_master_id, call.from_user.id)
            booking = result.booking

            if call.bot:
                await notify_booking_reassigned(
                    session,
                    call.bot,
                    booking,
                    outbox_id=result.outbox_id,
                )

            m_name = booking.master.full_name if booking.master else "Мастер"
            await call.answer(f"Мастер {m_name[:80]} назначен!", show_alert=False)
            text = (
                f"<b>Заявка #{booking.id} назначена мастеру {escape(m_name)}!</b>\n\n"
                f"{admin_booking_card(booking)}"
            )
            kb = admin_booking_keyboard(
                booking.id,
                booking.status,
                back_target,
                booking.client_user.telegram_id if booking.client_user else None,
            )
            await safe_edit_text(call.message, text, reply_markup=kb)
        except (ValueError, LookupError) as e:
            await call.answer(str(e)[:180], show_alert=True)
        except Exception as e:
            logger.error(f"Error in cb_admin_assign: {e}", exc_info=True)
            await call.answer("Не удалось переназначить мастера. Попробуйте позже.", show_alert=True)


@admin_bookings_router.callback_query(F.data.regexp(r"^admin_cancel:\d+(?::[^:]+)?$"))
async def cb_admin_cancel_prompt(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    booking_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if booking_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    back_target = parts[2] if len(parts) > 2 else "today"
    await safe_edit_text(
        call.message,
        f"<b>Отменить запись #{booking_id}?</b>\n\nКлиент получит уведомление, а слот вернётся в расписание.",
        reply_markup=admin_cancel_confirmation_keyboard(booking_id, back_target),
    )
    await call.answer()


@admin_bookings_router.callback_query(F.data.regexp(r"^admin_cancel:\d+:[^:]+:confirm$"))
async def cb_admin_cancel(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return

    parts = call.data.split(":")
    booking_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if booking_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    back_target = parts[2] if len(parts) > 2 else "today"
    async with _open_session() as session:
        try:
            result = await cancel_booking(
                session=session,
                booking_id=booking_id,
                actor_telegram_id=call.from_user.id,
                is_admin_action=True,
            )
            booking = result.booking

            text = (
                f"<b>Заявка #{booking.id} отменена</b>\n\n"
                f"{admin_booking_card(booking)}"
            )
            kb = admin_booking_keyboard(
                booking.id,
                booking.status,
                back_target=back_target,
                client_telegram_id=booking.client_user.telegram_id if booking.client_user else None,
            )
            edited = await safe_edit_text(call.message, text, reply_markup=kb)
            if call.bot:
                await notify_booking_cancelled(
                    session,
                    call.bot,
                    booking,
                    actor_role="admin",
                    sync_cards=True,
                    outbox_id=result.outbox_id,
                    skip_keys=message_sync_skip_keys(call.message) if edited else None,
                )
            await call.answer("Запись отменена")
        except (ValueError, LookupError) as e:
            await call.answer(str(e)[:180], show_alert=True)
        except Exception as e:
            logger.error(f"Error in cb_admin_cancel: {e}", exc_info=True)
            await call.answer("Не удалось отменить запись. Попробуйте позже.", show_alert=True)


@admin_bookings_router.callback_query(F.data.startswith("admin_complete:"))
async def cb_admin_complete(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return

    parts = call.data.split(":")
    booking_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if booking_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    back_target = parts[2] if len(parts) > 2 else "today"
    async with _open_session() as session:
        try:
            result = await complete_booking(session, booking_id, call.from_user.id)
            booking = result.booking
            text = (
                f"<b>Визит #{booking.id} успешно завершён и оплачен!</b>\n\n"
                f"{admin_booking_card(booking)}"
            )
            kb = admin_booking_keyboard(
                booking.id,
                booking.status,
                back_target=back_target,
                client_telegram_id=booking.client_user.telegram_id if booking.client_user else None,
            )
            await safe_edit_text(call.message, text, reply_markup=kb)
            if call.bot:
                await notify_booking_completed(
                    session,
                    call.bot,
                    booking,
                    sync_cards=True,
                    outbox_id=result.outbox_id,
                )
            await call.answer("Визит завершён и оплачен")
        except (ValueError, LookupError) as e:
            await call.answer(str(e)[:180], show_alert=True)
        except Exception as e:
            logger.error(f"Error in cb_admin_complete: {e}", exc_info=True)
            await call.answer("Не удалось завершить запись. Попробуйте позже.", show_alert=True)
