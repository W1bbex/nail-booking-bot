import html

from aiogram import F, Router
from aiogram.types import CallbackQuery

from core import booking_assignment_service
from core.database import get_session
from core.logger import setup_logger
from handlers.telegram_utils import safe_edit_text
from notifiers.booking_notifier import notify_master_claimed, notify_master_declined
from ui.dashboards import master_assigned_card
from ui.keyboards import back_to_menu_keyboard, master_assigned_keyboard

logger = setup_logger("handlers.master")
master_router = Router(name="master")


@master_router.callback_query(F.data.startswith("master_claim:"))
async def cb_master_claim(call: CallbackQuery) -> None:
    if not call.data:
        return
    parts = call.data.split(":")
    booking_id = int(parts[1])
    async with get_session() as session:
        try:
            result = await booking_assignment_service.claim_booking_by_master(
                session, booking_id, call.from_user.id
            )
            booking = result.booking
            msg = result.message
            if not result.ok or not booking:
                await call.answer(msg, show_alert=True)
                if "уже" in msg.lower() or "отменена" in msg.lower() or "отказались" in msg.lower():
                    await safe_edit_text(
                        call.message,
                        f"<b>Заявка #{booking_id}</b>\n\n{html.escape(msg)}",
                        reply_markup=back_to_menu_keyboard(),
                    )
                return

            card_text = master_assigned_card(booking, is_auto=False)
            kb = master_assigned_keyboard(booking.id)
            await safe_edit_text(call.message, card_text, reply_markup=kb)

            if call.bot and result.changed:
                await notify_master_claimed(
                    session,
                    call.bot,
                    booking,
                    claimer_telegram_id=call.from_user.id,
                    outbox_id=result.outbox_id,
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


@master_router.callback_query(F.data.startswith("master_decline:"))
async def cb_master_decline(call: CallbackQuery) -> None:
    if not call.data:
        return
    parts = call.data.split(":")
    booking_id = int(parts[1])
    async with get_session() as session:
        try:
            result = await booking_assignment_service.decline_booking_by_master(
                session, booking_id, call.from_user.id
            )
            booking = result.booking
            flow_status = result.message
            if not result.ok or not booking:
                await call.answer(flow_status[:180], show_alert=True)
                if "статусе" in flow_status.lower() or "не найдена" in flow_status.lower():
                    await safe_edit_text(
                        call.message,
                        f"<b>Заявка #{booking_id}</b>\n\n{html.escape(flow_status)}",
                        reply_markup=back_to_menu_keyboard(),
                    )
                return
            master_name = booking.master.full_name if booking.master else "Мастер"

            await safe_edit_text(
                call.message,
                f"<b>Заявка #{booking.id}</b>\n\nВы отказались от выполнения этого заказа.",
                reply_markup=back_to_menu_keyboard(),
            )
            await call.answer("Вы отказались от заказа", show_alert=False)

            if call.bot:
                await notify_master_declined(
                    session,
                    call.bot,
                    booking,
                    flow_status=flow_status,
                    master_name=master_name,
                    outbox_id=result.outbox_id,
                )

        except Exception as e:
            logger.error(f"Error in master_decline: {e}", exc_info=True)
            await call.answer("Не удалось отклонить заказ. Попробуйте позже.", show_alert=True)
