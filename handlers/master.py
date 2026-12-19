from __future__ import annotations

import html
from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery

from core import booking_assignment_service
from core.booking_assignment_service import get_master_decline_block_reason, is_booking_declinable_now
from core.booking_service import get_booking_with_relations
from core.database import get_session
from core.logger import setup_logger
from core.models import build_booking_version_token
from handlers.telegram_utils import (
    is_private_chat_event,
    message_sync_skip_keys,
    parse_callback_int,
    safe_edit_text,
)
from notifiers.booking_notifier import notify_master_claimed, notify_master_declined
from ui.dashboards import master_assigned_card
from ui.formatters import format_date
from ui.keyboards import (
    back_to_menu_keyboard,
    master_assigned_keyboard,
    master_decline_confirmation_keyboard,
)

logger = setup_logger("handlers.master")
master_router = Router(name="master")


def _is_assigned_master_for_booking(booking: Any, user_id: int) -> bool:
    return bool(
        booking
        and booking.master is not None
        and booking.master.telegram_id == user_id
        and booking.master.archived_at is None
    )


@master_router.callback_query(F.data.startswith("master_claim:"))
async def cb_master_claim(call: CallbackQuery) -> None:
    if not is_private_chat_event(call):
        await call.answer("Доступно только в личном чате", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    booking_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if booking_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    async with get_session() as session:
        try:
            result = await booking_assignment_service.claim_booking_by_master(
                session, booking_id, call.from_user.id
            )
            booking = result.booking
            msg = result.message
            if not result.ok or not booking:
                await call.answer(msg[:195], show_alert=True)
                if result.stale_card:
                    await safe_edit_text(
                        call.message,
                        f"<b>Заявка #{booking_id}</b>\n\n{html.escape(msg)}",
                        reply_markup=back_to_menu_keyboard(),
                    )
                return

            card_text = master_assigned_card(booking, is_auto=False)
            kb = master_assigned_keyboard(booking.id, build_booking_version_token(booking))
            edited = await safe_edit_text(call.message, card_text, reply_markup=kb)

            if call.bot and result.changed:
                await notify_master_claimed(
                    session,
                    call.bot,
                    booking,
                    claimer_telegram_id=call.from_user.id,
                    outbox_id=result.outbox_id,
                    skip_keys=message_sync_skip_keys(call.message) if edited else None,
                )

            await call.answer("Заказ успешно взят в работу!", show_alert=False)
        except ValueError as val_err:
            await call.answer(str(val_err)[:180], show_alert=True)
            await safe_edit_text(
                call.message,
                f"<b>Заявка #{booking_id}</b>\n\nЗаказ уже распределён или принят другим мастером.",
                reply_markup=back_to_menu_keyboard(),
            )
        except Exception as e:
            logger.error(f"Error in master_claim: {e}", exc_info=True)
            await call.answer("Не удалось принять заказ. Попробуйте позже.", show_alert=True)


@master_router.callback_query(F.data.regexp(r"^master_decline:\d+(?::[0-9a-f]{10})?$"))
async def cb_master_decline_prompt(call: CallbackQuery) -> None:
    if not is_private_chat_event(call):
        await call.answer("Доступно только в личном чате", show_alert=True)
        return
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
    if not _is_assigned_master_for_booking(booking, call.from_user.id):
        await call.answer("Вы не являетесь назначенным мастером этой записи", show_alert=True)
        return
    assert booking is not None
    current_version = build_booking_version_token(booking)
    if expected_version is not None and expected_version != current_version:
        can_decline = is_booking_declinable_now(booking)
        await safe_edit_text(
            call.message,
            master_assigned_card(booking, is_auto=False, is_actionable=can_decline),
            reply_markup=(
                master_assigned_keyboard(booking.id, current_version) if can_decline else None
            ),
        )
        await call.answer(
            "Параметры заказа изменились — карточка обновлена", show_alert=True
        )
        return
    block_reason = get_master_decline_block_reason(booking)
    if block_reason is not None:
        await safe_edit_text(
            call.message,
            f"<b>Заявка #{booking_id}</b>\n\n{html.escape(block_reason)}",
            reply_markup=back_to_menu_keyboard(),
        )
        await call.answer(block_reason[:195], show_alert=True)
        return
    await safe_edit_text(
        call.message,
        (
            f"<b>Отказаться от заказа #{booking_id}</b> "
            f"({format_date(booking.booking_date)} в {booking.start_time:%H:%M})?\n\n"
            "Заявка будет передана другому мастеру или клиенту на выбор."
        ),
        reply_markup=master_decline_confirmation_keyboard(booking_id, current_version),
    )
    await call.answer()


@master_router.callback_query(F.data.regexp(r"^master_decline:\d+:back$"))
async def cb_master_decline_back(call: CallbackQuery) -> None:
    if not is_private_chat_event(call):
        await call.answer("Доступно только в личном чате", show_alert=True)
        return
    if not call.data or not call.from_user:
        return
    booking_id = parse_callback_int(call.data.split(":")[1])
    if booking_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    async with get_session() as session:
        booking = await get_booking_with_relations(session, booking_id)
    if not _is_assigned_master_for_booking(booking, call.from_user.id):
        await call.answer("Вы не являетесь назначенным мастером этой записи", show_alert=True)
        return
    assert booking is not None
    if is_booking_declinable_now(booking):
        await safe_edit_text(
            call.message,
            master_assigned_card(booking, is_auto=False),
            reply_markup=master_assigned_keyboard(booking.id, build_booking_version_token(booking)),
        )
    elif booking.status in ("pending", "confirmed"):
        await safe_edit_text(
            call.message,
            master_assigned_card(booking, is_auto=False),
            reply_markup=None,
        )
    else:
        await safe_edit_text(
            call.message,
            f"<b>Заявка #{booking_id} больше не активна.</b>",
            reply_markup=back_to_menu_keyboard(),
        )
    await call.answer()


@master_router.callback_query(F.data.regexp(r"^master_decline:\d+(?::[0-9a-f]{10})?:confirm$"))
async def cb_master_decline(call: CallbackQuery) -> None:
    if not is_private_chat_event(call):
        await call.answer("Доступно только в личном чате", show_alert=True)
        return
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
            "Кнопка подтверждения устарела. Откройте актуальную карточку заказа.",
            show_alert=True,
        )
        return
    async with get_session() as session:
        try:
            result = await booking_assignment_service.decline_booking_by_master(
                session,
                booking_id,
                call.from_user.id,
                expected_version=expected_version,
            )
            booking = result.booking
            flow_status = result.message
            if not result.ok or not booking:
                await call.answer(flow_status[:195], show_alert=True)
                if result.stale_card:
                    await safe_edit_text(
                        call.message,
                        f"<b>Заявка #{booking_id}</b>\n\n{html.escape(flow_status)}",
                        reply_markup=back_to_menu_keyboard(),
                    )
                return
            master_name = booking.master.full_name if booking.master else "Мастер"

            edited = await safe_edit_text(
                call.message,
                f"<b>Заявка #{booking.id}</b>\n\nВы отказались от выполнения этого заказа.",
                reply_markup=back_to_menu_keyboard(),
            )
            await call.answer("Вы отказались от заказа", show_alert=False)

            if call.bot and result.changed:
                await notify_master_declined(
                    session,
                    call.bot,
                    booking,
                    flow_status=flow_status,
                    master_name=master_name,
                    outbox_id=result.outbox_id,
                    skip_keys=message_sync_skip_keys(call.message) if edited else None,
                )

        except Exception as e:
            logger.error(f"Error in master_decline: {e}", exc_info=True)
            await call.answer("Не удалось отклонить заказ. Попробуйте позже.", show_alert=True)
