import html

from aiogram import F, Router
from aiogram.types import CallbackQuery

from core import booking_service
from core.database import get_session
from core.logger import setup_logger
from notifiers.booking_notifier import notify_master_claimed, notify_master_declined
from ui.dashboards import master_assigned_card
from ui.keyboards import back_to_menu_keyboard, master_assigned_keyboard

logger = setup_logger("handlers.master")
master_router = Router(name="master")


@master_router.callback_query(F.data.startswith("master_claim:"))
async def cb_master_claim(call: CallbackQuery) -> None:
    parts = call.data.split(":")
    booking_id = int(parts[1])
    async with get_session() as session:
        try:
            ok, msg, booking = await booking_service.claim_booking_by_master(session, booking_id, call.from_user.id)
            if not ok or not booking:
                await call.answer(msg, show_alert=True)
                if "уже" in msg.lower() or "отменена" in msg.lower() or "отказались" in msg.lower():
                    try:
                        await call.message.edit_text(
                            f"<b>Заявка #{booking_id}</b>\n\n{html.escape(msg)}",
                            reply_markup=back_to_menu_keyboard(),
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass
                return

            card_text = master_assigned_card(booking, is_auto=False)
            kb = master_assigned_keyboard(booking.id)
            try:
                await call.message.edit_text(card_text, reply_markup=kb, parse_mode="HTML")
            except Exception:
                pass

            if call.bot and getattr(booking, "_just_claimed", False):
                await notify_master_claimed(
                    session,
                    call.bot,
                    booking,
                    claimer_telegram_id=call.from_user.id,
                    outbox_id=getattr(booking, "_outbox_id", None),
                )

            await call.answer("Заказ успешно взят в работу!", show_alert=False)
        except ValueError as val_err:
            await call.answer(str(val_err)[:180], show_alert=True)
            try:
                await call.message.edit_text(
                    f"<b>Заявка #{booking_id}</b>\n\nЗаказ уже распределён или принят другим мастером.",
                    reply_markup=back_to_menu_keyboard(),
                    parse_mode="HTML",
                )
            except Exception:
                pass
        except Exception as e:
            logger.error(f"Error in master_claim: {e}", exc_info=True)
            await call.answer("Не удалось принять заказ. Попробуйте позже.", show_alert=True)


@master_router.callback_query(F.data.startswith("master_decline:"))
async def cb_master_decline(call: CallbackQuery) -> None:
    parts = call.data.split(":")
    booking_id = int(parts[1])
    async with get_session() as session:
        try:
            ok, flow_status, booking = await booking_service.decline_booking_by_master(session, booking_id, call.from_user.id)
            if not ok or not booking:
                await call.answer(flow_status[:180], show_alert=True)
                if "статусе" in flow_status.lower() or "не найдена" in flow_status.lower():
                    try:
                        await call.message.edit_text(
                            f"<b>Заявка #{booking_id}</b>\n\n{html.escape(flow_status)}",
                            reply_markup=back_to_menu_keyboard(),
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass
                return
            master_name = booking.master.full_name if booking.master else "Мастер"

            try:
                await call.message.edit_text(
                    f"<b>Заявка #{booking.id}</b>\n\nВы отказались от выполнения этого заказа.",
                    reply_markup=back_to_menu_keyboard(),
                    parse_mode="HTML",
                )
            except Exception:
                pass
            await call.answer("Вы отказались от заказа", show_alert=False)

            if call.bot:
                await notify_master_declined(
                    session,
                    call.bot,
                    booking,
                    flow_status=flow_status,
                    master_name=master_name,
                    outbox_id=getattr(booking, "_outbox_id", None),
                )

        except Exception as e:
            logger.error(f"Error in master_decline: {e}", exc_info=True)
            await call.answer("Не удалось отклонить заказ. Попробуйте позже.", show_alert=True)
