"""Synchronization of tracked Telegram admin/master/claim cards for bookings."""
from typing import Any, List, Optional, Set, Tuple

from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.booking_assignment_service import is_booking_declinable_now
from core.config import settings
from core.logger import setup_logger
from core.models import Booking, BookingMessage, Master, build_booking_version_token
from notifiers.telegram_errors import (
    is_button_user_error,
    is_delivery_handled,
    is_harmless_edit_error,
    is_permanent_telegram_error,
    is_unrecoverable_edit_error,
    record_retry_delay,
    strip_tg_user_buttons,
)
from ui.formatters import clamp_telegram_html
from ui.keyboards import admin_booking_keyboard, master_assigned_keyboard, master_claim_keyboard
from ui.notifications import (
    master_claim_summary,
    render_admin_card_text,
    render_master_card_text,
    render_master_claim_sync_text,
)

logger = setup_logger("booking_notifier")


async def _edit_with_tg_user_fallback(
    bot: Any,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: Any,
) -> None:
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode="HTML",
        )
    except Exception as edit_err:
        fallback_kb = strip_tg_user_buttons(reply_markup) if is_button_user_error(edit_err) else None
        if fallback_kb is None:
            raise
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup=fallback_kb if fallback_kb.inline_keyboard else None,
            parse_mode="HTML",
        )


async def _load_declined_master_telegram_ids(
    session: AsyncSession,
    booking: Booking,
) -> Set[int]:
    declined_ids = [
        int(x) for x in (booking.declined_master_ids or "").split(",") if x.strip().isdigit()
    ]
    if not declined_ids:
        return set()
    declined_res = await session.execute(
        select(Master.telegram_id).where(Master.id.in_(declined_ids), Master.telegram_id.is_not(None))
    )
    return {int(tid) for tid in declined_res.scalars().all() if tid is not None}


async def _sync_admin_card(
    bot: Any,
    tm: BookingMessage,
    booking: Booking,
    card_text: str,
    current_admin_ids: Set[int],
) -> bool:
    if tm.chat_id not in current_admin_ids:
        revoked_text = (
            f"<b>Доступ к заявке #{booking.id} закрыт</b>\n\n"
            "Вы больше не являетесь администратором студии."
        )
        await bot.edit_message_text(
            chat_id=tm.chat_id,
            message_id=tm.message_id,
            text=revoked_text,
            reply_markup=None,
            parse_mode="HTML",
        )
        return True
    kb = admin_booking_keyboard(
        booking.id,
        booking.status,
        client_telegram_id=booking.client_user.telegram_id if booking.client_user else None,
    )
    await _edit_with_tg_user_fallback(bot, tm.chat_id, tm.message_id, card_text, kb)
    return False


async def _sync_master_card(
    bot: Any,
    tm: BookingMessage,
    booking: Booking,
    *,
    is_current_master_chat: bool,
) -> None:
    is_actionable = is_booking_declinable_now(booking)
    card_kb: Optional[InlineKeyboardMarkup] = (
        master_assigned_keyboard(booking.id, build_booking_version_token(booking))
        if is_current_master_chat and is_actionable
        else None
    )
    text = clamp_telegram_html(
        render_master_card_text(
            booking,
            is_assigned=is_current_master_chat,
            is_actionable=is_actionable,
        )
    )
    await bot.edit_message_text(
        chat_id=tm.chat_id,
        message_id=tm.message_id,
        text=text,
        reply_markup=card_kb,
        parse_mode="HTML",
    )


async def _sync_master_claim_card(
    bot: Any,
    tm: BookingMessage,
    booking: Booking,
    *,
    is_current_master_chat: bool,
    claim_summary: str,
) -> None:
    text, kb_kind = render_master_claim_sync_text(
        booking,
        is_assigned_chat=is_current_master_chat,
        claim_summary=claim_summary,
    )
    text = clamp_telegram_html(text)
    claim_kb: Optional[InlineKeyboardMarkup] = None
    if kb_kind == "assigned":
        claim_kb = (
            master_assigned_keyboard(booking.id, build_booking_version_token(booking))
            if is_booking_declinable_now(booking)
            else None
        )
    elif kb_kind == "claim":
        claim_kb = master_claim_keyboard(booking.id)
    await bot.edit_message_text(
        chat_id=tm.chat_id,
        message_id=tm.message_id,
        text=text,
        reply_markup=claim_kb,
        parse_mode="HTML",
    )


async def _sync_tracked_message(
    bot: Any,
    tm: BookingMessage,
    booking: Booking,
    *,
    card_text: str,
    claim_summary: str,
    current_admin_ids: Set[int],
    declined_tg_ids: Set[int],
) -> Tuple[bool, bool]:
    is_current_master_chat = bool(
        booking.master is not None and booking.master.telegram_id == tm.chat_id
    )
    if (
        tm.kind in ("master_card", "master_claim")
        and tm.chat_id in declined_tg_ids
        and not is_current_master_chat
    ):
        return True, False
    if tm.kind == "admin_card":
        revoked = await _sync_admin_card(bot, tm, booking, card_text, current_admin_ids)
        return False, revoked
    if tm.kind == "master_card":
        await _sync_master_card(bot, tm, booking, is_current_master_chat=is_current_master_chat)
    elif tm.kind == "master_claim":
        await _sync_master_claim_card(
            bot,
            tm,
            booking,
            is_current_master_chat=is_current_master_chat,
            claim_summary=claim_summary,
        )
    return False, False


def _handle_sync_edit_error(
    err: Exception,
    tm: BookingMessage,
    sync_key: str,
    *,
    stale_msg_ids: List[int],
    errors: List[str],
    handled_keys: Optional[Set[str]],
    permanent_errors: Optional[List[str]],
    retry_delays: Optional[List[int]],
) -> None:
    if is_harmless_edit_error(err):
        logger.debug(f"Harmless booking card sync skip for message {tm.message_id} in chat {tm.chat_id}: {err}")
        if is_unrecoverable_edit_error(err):
            stale_msg_ids.append(tm.id)
        if handled_keys is not None:
            handled_keys.add(sync_key)
        return
    err_entry = f"sync:{tm.chat_id}:{tm.message_id}:{err}"
    if is_permanent_telegram_error(err):
        logger.warning(f"Permanent booking card sync error for message {tm.message_id} in chat {tm.chat_id}: {err}")
        stale_msg_ids.append(tm.id)
        if handled_keys is not None:
            handled_keys.add(sync_key)
        if permanent_errors is not None:
            permanent_errors.append(err_entry)
        else:
            errors.append(err_entry)
        return
    record_retry_delay(retry_delays, err)
    logger.warning(f"Could not sync booking message {tm.message_id} in chat {tm.chat_id}: {err}")
    errors.append(err_entry)


async def _prune_stale_booking_messages(
    session: AsyncSession,
    booking_id: int,
    stale_msg_ids: List[int],
) -> None:
    if not stale_msg_ids:
        return
    try:
        await session.execute(
            delete(BookingMessage).where(BookingMessage.id.in_(stale_msg_ids))
        )
        await session.commit()
    except SQLAlchemyError as del_err:
        if session.in_transaction():
            await session.rollback()
        logger.warning(f"Could not prune stale tracked messages for booking #{booking_id}: {del_err}")


async def sync_booking_messages(
    session: AsyncSession,
    bot: Any,
    booking_id: int,
    *,
    skip_keys: Optional[Set[Any]] = None,
    handled_keys: Optional[Set[str]] = None,
    permanent_errors: Optional[List[str]] = None,
    retry_delays: Optional[List[int]] = None,
) -> List[str]:
    """Update all tracked Telegram admin/master/claim cards to match the current booking state."""
    if not bot:
        return []

    booking = (
        await session.execute(
            select(Booking)
            .options(
                selectinload(Booking.client_user),
                selectinload(Booking.master),
                selectinload(Booking.service),
            )
            .where(Booking.id == booking_id)
        )
    ).scalar_one_or_none()
    if not booking:
        return []

    tracked_msgs = list(
        (await session.execute(select(BookingMessage).where(BookingMessage.booking_id == booking_id)))
        .scalars()
        .all()
    )
    if not tracked_msgs:
        return []

    card_text = clamp_telegram_html(render_admin_card_text(booking))
    claim_summary = master_claim_summary(booking)
    declined_tg_ids = await _load_declined_master_telegram_ids(session, booking)
    current_admin_ids = set(settings.admin_telegram_ids)
    stale_msg_ids: List[int] = []
    errors: List[str] = []
    try:
        for tm in tracked_msgs:
            sync_key = f"sync:{tm.chat_id}:{tm.message_id}"
            if is_delivery_handled(skip_keys, sync_key, -1):
                continue
            try:
                skipped, is_stale = await _sync_tracked_message(
                    bot,
                    tm,
                    booking,
                    card_text=card_text,
                    claim_summary=claim_summary,
                    current_admin_ids=current_admin_ids,
                    declined_tg_ids=declined_tg_ids,
                )
                if skipped:
                    continue
                if is_stale:
                    stale_msg_ids.append(tm.id)
                if handled_keys is not None:
                    handled_keys.add(sync_key)
            except Exception as err:
                _handle_sync_edit_error(
                    err,
                    tm,
                    sync_key,
                    stale_msg_ids=stale_msg_ids,
                    errors=errors,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                    retry_delays=retry_delays,
                )
    finally:
        # Keep SQLite write lock strictly out of the Telegram edit loop above.
        await _prune_stale_booking_messages(session, booking_id, stale_msg_ids)
    return errors
