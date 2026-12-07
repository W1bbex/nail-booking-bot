import logging
from typing import Any, List, Optional, Set

from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.config import settings
from core.logger import setup_logger
from core.models import Booking, BookingMessage, Master
from core.schedule_service import get_free_active_masters
from ui.dashboards import master_assigned_card, master_order_broadcast_card
from ui.keyboards import admin_booking_keyboard, master_assigned_keyboard, master_claim_keyboard
from ui.notifications import (
    master_claim_summary,
    render_admin_card_text,
    render_master_card_text,
    render_master_claim_sync_text,
)

logger = setup_logger("booking_notifier")

_PERMANENT_TG_ERROR_MARKERS = (
    "bot was blocked",
    "user is deactivated",
    "chat not found",
    "chat_not_found",
    "bot can't initiate conversation",
    "peer_id_invalid",
    "have no rights to send",
    "forbidden:",
)


_HARMLESS_EDIT_ERROR_MARKERS = (
    "message is not modified",
    "message to edit not found",
    "message can't be edited",
    "message_id_invalid",
)


def is_permanent_telegram_error(err: Exception | str) -> bool:
    """Return True when Telegram failure indicates an unreachable recipient rather than transient outage."""
    msg = str(err).lower()
    return any(marker in msg for marker in _PERMANENT_TG_ERROR_MARKERS)


def is_harmless_edit_error(err: Exception | str) -> bool:
    """Return True when Telegram edit failure means the card is already missing or unchanged."""
    msg = str(err).lower()
    return any(marker in msg for marker in _HARMLESS_EDIT_ERROR_MARKERS)


def is_delivery_handled(skip_keys: Optional[Set[Any]], key: str, chat_id: int) -> bool:
    if not skip_keys:
        return False
    return key in skip_keys or chat_id in skip_keys


async def send_telegram_message(
    bot: Any,
    chat_id: int,
    text: str,
    *,
    reply_markup: Any = None,
    positional: bool = False,
) -> Any:
    kwargs: dict[str, Any] = {"parse_mode": "HTML"}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if positional:
        return await bot.send_message(chat_id, text, **kwargs)
    return await bot.send_message(chat_id=chat_id, text=text, **kwargs)


async def record_booking_message(
    session: AsyncSession,
    booking_id: int,
    chat_id: int,
    message_id: int,
    kind: str = "admin_card",
) -> BookingMessage:
    entry = BookingMessage(
        booking_id=booking_id,
        chat_id=chat_id,
        message_id=message_id,
        kind=kind,
    )
    session.add(entry)
    await session.commit()
    return entry


async def existing_card_chats(
    session: Optional[AsyncSession],
    booking_id: Optional[int],
    kind: Optional[str],
) -> Set[int]:
    if session is None or booking_id is None or not kind:
        return set()
    res = await session.execute(
        select(BookingMessage.chat_id).where(
            BookingMessage.booking_id == booking_id,
            BookingMessage.kind == kind,
        )
    )
    return {int(cid) for cid in res.scalars().all()}


async def notify_admins(
    bot: Any,
    text: str,
    *,
    reply_markup: Any = None,
    exclude_telegram_id: Optional[int] = None,
    session: Optional[AsyncSession] = None,
    booking_id: Optional[int] = None,
    record_kind: Optional[str] = None,
    positional: bool = False,
    log_level: int = logging.WARNING,
    dedup_sent: bool = False,
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    handled_chats: Optional[Set[int]] = None,
    handled_keys: Optional[Set[str]] = None,
    permanent_errors: Optional[List[str]] = None,
) -> List[str]:
    errors: List[str] = []
    sent_chats = await existing_card_chats(session, booking_id, record_kind) if dedup_sent else set()
    effective_skip: Set[Any] = set(skip_chats or ())
    if skip_keys:
        effective_skip |= skip_keys
    for admin_id in settings.admin_telegram_ids:
        if exclude_telegram_id is not None and admin_id == exclude_telegram_id:
            continue
        delivery_key = f"admin:{admin_id}"
        if admin_id in sent_chats or is_delivery_handled(effective_skip, delivery_key, admin_id):
            continue
        try:
            sent_msg = await send_telegram_message(
                bot,
                admin_id,
                text,
                reply_markup=reply_markup,
                positional=positional,
            )
            if handled_keys is not None:
                handled_keys.add(delivery_key)
            if handled_chats is not None:
                handled_chats.add(admin_id)
            msg_id = getattr(sent_msg, "message_id", None)
            if session is not None and booking_id is not None and record_kind and isinstance(msg_id, int):
                await record_booking_message(session, booking_id, admin_id, msg_id, record_kind)
        except Exception as err:
            err_entry = f"admin:{admin_id}:{err}"
            if is_permanent_telegram_error(err):
                if handled_keys is not None:
                    handled_keys.add(delivery_key)
                if handled_chats is not None:
                    handled_chats.add(admin_id)
                if permanent_errors is not None:
                    permanent_errors.append(err_entry)
                else:
                    errors.append(err_entry)
            else:
                errors.append(err_entry)
            logger.log(
                log_level,
                f"Failed to notify admin {admin_id} for booking #{booking_id}: {err}",
                exc_info=(log_level >= logging.ERROR),
            )
    return errors


async def notify_client_message(
    bot: Any,
    booking: Booking,
    text: str,
    *,
    client_telegram_id: Optional[int] = None,
    reply_markup: Any = None,
    positional: bool = False,
    log_level: int = logging.WARNING,
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    handled_chats: Optional[Set[int]] = None,
    handled_keys: Optional[Set[str]] = None,
    permanent_errors: Optional[List[str]] = None,
) -> List[str]:
    target_tg_id = client_telegram_id
    if target_tg_id is None and booking.client_user:
        target_tg_id = booking.client_user.telegram_id
    if not target_tg_id or target_tg_id <= 0:
        return []
    delivery_key = f"client:{target_tg_id}"
    effective_skip: Set[Any] = set(skip_chats or ())
    if skip_keys:
        effective_skip |= skip_keys
    if is_delivery_handled(effective_skip, delivery_key, target_tg_id):
        return []
    try:
        await send_telegram_message(
            bot,
            target_tg_id,
            text,
            reply_markup=reply_markup,
            positional=positional,
        )
        if handled_keys is not None:
            handled_keys.add(delivery_key)
        if handled_chats is not None:
            handled_chats.add(target_tg_id)
        return []
    except Exception as err:
        err_entry = f"client:{target_tg_id}:{err}"
        logger.log(
            log_level,
            f"Failed to notify client ({target_tg_id}) for booking #{booking.id}: {err}",
            exc_info=(log_level >= logging.ERROR),
        )
        if is_permanent_telegram_error(err):
            if handled_keys is not None:
                handled_keys.add(delivery_key)
            if handled_chats is not None:
                handled_chats.add(target_tg_id)
            if permanent_errors is not None:
                permanent_errors.append(err_entry)
                return []
        return [err_entry]


async def broadcast_to_free_masters(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    exclude_ids: Optional[List[int]] = None,
    free_masters: Optional[List[Any]] = None,
    log_level: int = logging.WARNING,
    dedup_sent: bool = False,
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    handled_chats: Optional[Set[int]] = None,
    handled_keys: Optional[Set[str]] = None,
    permanent_errors: Optional[List[str]] = None,
) -> List[str]:
    errors: List[str] = []
    masters = free_masters
    if masters is None:
        masters = await get_free_active_masters(
            session,
            booking.booking_date,
            booking.start_time,
            booking.end_time,
            exclude_ids=exclude_ids,
            exclude_booking_id=booking.id,
        )
    sent_chats = await existing_card_chats(session, booking.id, "master_claim") if dedup_sent else set()
    effective_skip: Set[Any] = set(skip_chats or ())
    if skip_keys:
        effective_skip |= skip_keys
    claim_text = master_order_broadcast_card(booking)
    claim_kb = master_claim_keyboard(booking.id)
    for fm in masters:
        if not fm.telegram_id:
            continue
        delivery_key = f"master_claim:{fm.telegram_id}"
        if fm.telegram_id in sent_chats or is_delivery_handled(effective_skip, delivery_key, fm.telegram_id):
            continue
        try:
            sent_msg = await send_telegram_message(
                bot,
                fm.telegram_id,
                claim_text,
                reply_markup=claim_kb,
            )
            if handled_keys is not None:
                handled_keys.add(delivery_key)
            if handled_chats is not None:
                handled_chats.add(fm.telegram_id)
            msg_id = getattr(sent_msg, "message_id", None)
            if isinstance(msg_id, int):
                await record_booking_message(session, booking.id, fm.telegram_id, msg_id, "master_claim")
        except Exception as err:
            err_entry = f"master_broadcast:{fm.telegram_id}:{err}"
            if is_permanent_telegram_error(err):
                if handled_keys is not None:
                    handled_keys.add(delivery_key)
                if handled_chats is not None:
                    handled_chats.add(fm.telegram_id)
                if permanent_errors is not None:
                    permanent_errors.append(err_entry)
                else:
                    errors.append(err_entry)
            else:
                errors.append(err_entry)
            logger.log(
                log_level,
                f"Failed to broadcast claim to master {fm.id} ({fm.telegram_id}) for booking #{booking.id}: {err}",
                exc_info=(log_level >= logging.ERROR),
            )
    return errors


async def notify_assigned_master(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    is_auto: bool = False,
    record_card: bool = True,
    dedup_sent: bool = False,
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    handled_chats: Optional[Set[int]] = None,
    handled_keys: Optional[Set[str]] = None,
    permanent_errors: Optional[List[str]] = None,
    log_level: int = logging.WARNING,
) -> List[str]:
    if not booking.master or not booking.master.telegram_id:
        return []
    delivery_key = f"master_card:{booking.master.telegram_id}"
    effective_skip: Set[Any] = set(skip_chats or ())
    if skip_keys:
        effective_skip |= skip_keys
    if is_delivery_handled(effective_skip, delivery_key, booking.master.telegram_id):
        return []
    if dedup_sent:
        sent_chats = await existing_card_chats(session, booking.id, "master_card")
        if booking.master.telegram_id in sent_chats:
            return []
    try:
        sent_msg = await send_telegram_message(
            bot,
            booking.master.telegram_id,
            master_assigned_card(booking, is_auto=is_auto),
            reply_markup=master_assigned_keyboard(booking.id),
        )
        if handled_keys is not None:
            handled_keys.add(delivery_key)
        if handled_chats is not None:
            handled_chats.add(booking.master.telegram_id)
        msg_id = getattr(sent_msg, "message_id", None)
        if record_card and isinstance(msg_id, int):
            await record_booking_message(
                session,
                booking.id,
                booking.master.telegram_id,
                msg_id,
                "master_card",
            )
        return []
    except Exception as err:
        err_entry = f"master:{booking.master.telegram_id}:{err}"
        logger.log(
            log_level,
            f"Failed to notify assigned master for booking #{booking.id}: {err}",
            exc_info=(log_level >= logging.ERROR),
        )
        if is_permanent_telegram_error(err):
            if handled_keys is not None:
                handled_keys.add(delivery_key)
            if handled_chats is not None:
                handled_chats.add(booking.master.telegram_id)
            if permanent_errors is not None:
                permanent_errors.append(err_entry)
                return []
        return [err_entry]


async def sync_booking_messages(
    session: AsyncSession,
    bot: Any,
    booking_id: int,
    *,
    skip_keys: Optional[Set[Any]] = None,
    handled_keys: Optional[Set[str]] = None,
    permanent_errors: Optional[List[str]] = None,
) -> List[str]:
    """Update all tracked Telegram admin/master/claim cards to match the current booking state."""
    if not bot:
        return []

    res = await session.execute(
        select(Booking)
        .options(
            selectinload(Booking.client_user),
            selectinload(Booking.master),
            selectinload(Booking.service),
        )
        .where(Booking.id == booking_id)
    )
    booking = res.scalar_one_or_none()
    if not booking:
        return []

    msgs_res = await session.execute(
        select(BookingMessage).where(BookingMessage.booking_id == booking_id)
    )
    tracked_msgs = list(msgs_res.scalars().all())
    if not tracked_msgs:
        return []

    card_text = render_admin_card_text(booking)
    claim_summary = master_claim_summary(booking)

    declined_ids = [
        int(x) for x in (booking.declined_master_ids or "").split(",") if x.strip().isdigit()
    ]
    declined_tg_ids: Set[int] = set()
    if declined_ids:
        declined_res = await session.execute(
            select(Master.telegram_id).where(Master.id.in_(declined_ids), Master.telegram_id.is_not(None))
        )
        declined_tg_ids = {int(tid) for tid in declined_res.scalars().all() if tid is not None}

    errors: List[str] = []
    for tm in tracked_msgs:
        sync_key = f"sync:{tm.chat_id}:{tm.message_id}"
        if is_delivery_handled(skip_keys, sync_key, -1):
            continue
        try:
            if tm.kind in ("master_card", "master_claim") and tm.chat_id in declined_tg_ids:
                continue
            if tm.kind == "admin_card":
                kb = admin_booking_keyboard(
                    booking.id,
                    booking.status,
                    client_telegram_id=booking.client_user.telegram_id if booking.client_user else None,
                )
                await bot.edit_message_text(
                    chat_id=tm.chat_id,
                    message_id=tm.message_id,
                    text=card_text,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            elif tm.kind == "master_card":
                is_assigned = booking.master is not None and booking.master.telegram_id == tm.chat_id
                is_actionable = booking.status in ("pending", "confirmed")
                card_kb: Optional[InlineKeyboardMarkup] = (
                    master_assigned_keyboard(booking.id) if is_assigned and is_actionable else None
                )
                text = render_master_card_text(
                    booking,
                    is_assigned=is_assigned,
                    is_actionable=is_actionable,
                )
                await bot.edit_message_text(
                    chat_id=tm.chat_id,
                    message_id=tm.message_id,
                    text=text,
                    reply_markup=card_kb,
                    parse_mode="HTML",
                )
            elif tm.kind == "master_claim":
                is_assigned_chat = bool(booking.master and booking.master.telegram_id == tm.chat_id)
                text, kb_kind = render_master_claim_sync_text(
                    booking,
                    is_assigned_chat=is_assigned_chat,
                    claim_summary=claim_summary,
                )
                if kb_kind == "assigned":
                    kb = master_assigned_keyboard(booking.id)
                elif kb_kind == "claim":
                    kb = master_claim_keyboard(booking.id)
                else:
                    kb = None
                await bot.edit_message_text(
                    chat_id=tm.chat_id,
                    message_id=tm.message_id,
                    text=text,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            if handled_keys is not None:
                handled_keys.add(sync_key)
        except Exception as e:
            if is_harmless_edit_error(e):
                logger.debug(f"Harmless booking card sync skip for message {tm.message_id} in chat {tm.chat_id}: {e}")
                if handled_keys is not None:
                    handled_keys.add(sync_key)
                continue
            err_entry = f"sync:{tm.chat_id}:{tm.message_id}:{e}"
            if is_permanent_telegram_error(e):
                logger.warning(f"Permanent booking card sync error for message {tm.message_id} in chat {tm.chat_id}: {e}")
                if handled_keys is not None:
                    handled_keys.add(sync_key)
                if permanent_errors is not None:
                    permanent_errors.append(err_entry)
                else:
                    errors.append(err_entry)
            else:
                logger.warning(f"Could not sync booking message {tm.message_id} in chat {tm.chat_id}: {e}")
                errors.append(err_entry)
    return errors
