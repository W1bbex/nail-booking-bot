"""Low-level Telegram notification sending and BookingMessage tracking helpers."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.logger import setup_logger
from core.master_actions_service import is_booking_declinable_now
from core.models import Booking, BookingMessage, build_booking_version_token
from core.schedule_service import get_free_active_masters
from notifiers.card_sync import sync_booking_messages as sync_booking_messages
from notifiers.telegram_errors import (
    extract_retry_after_seconds as extract_retry_after_seconds,
)
from notifiers.telegram_errors import (
    is_button_user_error,
    record_retry_delay,
    strip_tg_user_buttons,
)
from notifiers.telegram_errors import (
    is_delivery_handled as is_delivery_handled,
)
from notifiers.telegram_errors import (
    is_harmless_edit_error as is_harmless_edit_error,
)
from notifiers.telegram_errors import (
    is_missing_message_error as is_missing_message_error,
)
from notifiers.telegram_errors import (
    is_permanent_telegram_error as is_permanent_telegram_error,
)
from notifiers.telegram_errors import (
    is_unrecoverable_edit_error as is_unrecoverable_edit_error,
)
from ui.dashboards import master_assigned_card, master_order_broadcast_card
from ui.formatters import clamp_telegram_html
from ui.keyboards import master_assigned_keyboard, master_claim_keyboard

logger = setup_logger("booking_notifier")


async def send_telegram_message(
    bot: Any,
    chat_id: int,
    text: str,
    *,
    reply_markup: Any = None,
    positional: bool = False,
) -> Any:
    safe_text = clamp_telegram_html(text)
    kwargs: dict[str, Any] = {"parse_mode": "HTML"}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if positional:
        return await bot.send_message(chat_id, safe_text, **kwargs)
    return await bot.send_message(chat_id=chat_id, text=safe_text, **kwargs)


async def _send_with_tg_user_fallback(
    bot: Any,
    chat_id: int,
    text: str,
    *,
    reply_markup: Any = None,
    positional: bool = False,
) -> Any:
    try:
        return await send_telegram_message(
            bot,
            chat_id,
            text,
            reply_markup=reply_markup,
            positional=positional,
        )
    except Exception as send_err:
        fallback_markup = (
            strip_tg_user_buttons(reply_markup) if is_button_user_error(send_err) else None
        )
        if fallback_markup is None:
            raise
        return await send_telegram_message(
            bot,
            chat_id,
            text,
            reply_markup=fallback_markup if fallback_markup.inline_keyboard else None,
            positional=positional,
        )


async def record_booking_message(
    session: AsyncSession,
    booking_id: int,
    chat_id: int,
    message_id: int,
    kind: str = "admin_card",
    *,
    commit: bool = False,
) -> BookingMessage | None:
    entry = BookingMessage(
        booking_id=booking_id,
        chat_id=chat_id,
        message_id=message_id,
        kind=kind,
    )
    try:
        async with session.begin_nested():
            session.add(entry)
            await session.flush()
        if commit:
            # Avoid expiring caller-held Booking/relationship state on expire_on_commit=True sessions
            prev_expire = session.sync_session.expire_on_commit
            session.sync_session.expire_on_commit = False
            try:
                await session.commit()
            finally:
                session.sync_session.expire_on_commit = prev_expire
        return entry
    except SQLAlchemyError as db_err:
        if commit and session.in_transaction() and not session.sync_session.is_active:
            await session.rollback()
        logger.warning(
            f"Failed to persist booking message {message_id} in chat {chat_id} for booking #{booking_id}: {db_err}"
        )
        return None


async def existing_card_chats(
    session: AsyncSession | None,
    booking_id: int | None,
    kind: str | Sequence[str] | None,
) -> set[int]:
    if session is None or booking_id is None or not kind:
        return set()
    if isinstance(kind, str):
        clause = BookingMessage.kind == kind
    else:
        kinds = [k for k in kind if k]
        if not kinds:
            return set()
        clause = BookingMessage.kind.in_(kinds)
    res = await session.execute(
        select(BookingMessage.chat_id).where(
            BookingMessage.booking_id == booking_id,
            clause,
        )
    )
    return {int(cid) for cid in res.scalars().all()}


def _record_send_failure(
    err: Exception,
    err_entry: str,
    delivery_key: str,
    errors: list[str],
    *,
    log_message: str,
    log_level: int,
    handled_keys: set[str] | None,
    permanent_errors: list[str] | None,
    retry_delays: list[int] | None,
) -> None:
    if is_permanent_telegram_error(err):
        if handled_keys is not None:
            handled_keys.add(delivery_key)
        if permanent_errors is not None:
            permanent_errors.append(err_entry)
        else:
            errors.append(err_entry)
    else:
        record_retry_delay(retry_delays, err)
        errors.append(err_entry)
    logger.log(log_level, log_message, exc_info=(log_level >= logging.ERROR))


async def notify_admins(
    bot: Any,
    text: str,
    *,
    reply_markup: Any = None,
    exclude_telegram_id: int | None = None,
    session: AsyncSession | None = None,
    booking_id: int | None = None,
    record_kind: str | None = None,
    positional: bool = False,
    log_level: int = logging.WARNING,
    dedup_sent: bool = False,
    skip_keys: set[Any] | None = None,
    handled_keys: set[str] | None = None,
    permanent_errors: list[str] | None = None,
    retry_delays: list[int] | None = None,
) -> list[str]:
    errors: list[str] = []
    sent_chats = await existing_card_chats(session, booking_id, record_kind) if dedup_sent else set()
    effective_skip: set[Any] = set(skip_keys or ())
    pending_records: list[tuple[int, int, str]] = []
    try:
        for admin_id in settings.admin_telegram_ids:
            if exclude_telegram_id is not None and admin_id == exclude_telegram_id:
                continue
            delivery_key = f"admin:{admin_id}"
            if admin_id in sent_chats or is_delivery_handled(effective_skip, delivery_key, admin_id):
                continue
            try:
                sent_msg = await _send_with_tg_user_fallback(
                    bot,
                    admin_id,
                    text,
                    reply_markup=reply_markup,
                    positional=positional,
                )
                if handled_keys is not None:
                    handled_keys.add(delivery_key)
                msg_id = getattr(sent_msg, "message_id", None)
                if session is not None and booking_id is not None and record_kind and isinstance(msg_id, int):
                    pending_records.append((admin_id, msg_id, record_kind))
            except Exception as err:
                _record_send_failure(
                    err,
                    f"admin:{admin_id}:{err}",
                    delivery_key,
                    errors,
                    log_message=f"Failed to notify admin {admin_id} for booking #{booking_id}: {err}",
                    log_level=log_level,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                    retry_delays=retry_delays,
                )
    finally:
        if session is not None and booking_id is not None and pending_records:
            for chat_id, msg_id, rec_kind in pending_records:
                await record_booking_message(session, booking_id, chat_id, msg_id, rec_kind, commit=True)
    return errors


async def notify_client_message(
    bot: Any,
    booking: Booking,
    text: str,
    *,
    client_telegram_id: int | None = None,
    reply_markup: Any = None,
    positional: bool = False,
    log_level: int = logging.WARNING,
    skip_keys: set[Any] | None = None,
    handled_keys: set[str] | None = None,
    permanent_errors: list[str] | None = None,
    retry_delays: list[int] | None = None,
) -> list[str]:
    target_tg_id = client_telegram_id
    if target_tg_id is None and booking.client_user:
        target_tg_id = booking.client_user.telegram_id
    if not target_tg_id or target_tg_id <= 0:
        return []
    delivery_key = f"client:{target_tg_id}"
    effective_skip: set[Any] = set(skip_keys or ())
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
            if permanent_errors is not None:
                permanent_errors.append(err_entry)
                return []
        record_retry_delay(retry_delays, err)
        return [err_entry]


async def broadcast_to_free_masters(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    exclude_ids: list[int] | None = None,
    free_masters: list[Any] | None = None,
    log_level: int = logging.WARNING,
    dedup_sent: bool = False,
    skip_keys: set[Any] | None = None,
    handled_keys: set[str] | None = None,
    permanent_errors: list[str] | None = None,
    retry_delays: list[int] | None = None,
) -> list[str]:
    errors: list[str] = []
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
    effective_skip: set[Any] = set(skip_keys or ())
    claim_text = master_order_broadcast_card(booking)
    claim_kb = master_claim_keyboard(booking.id)
    pending_records: list[tuple[int, int]] = []
    try:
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
                msg_id = getattr(sent_msg, "message_id", None)
                if isinstance(msg_id, int):
                    pending_records.append((fm.telegram_id, msg_id))
            except Exception as err:
                _record_send_failure(
                    err,
                    f"master_broadcast:{fm.telegram_id}:{err}",
                    delivery_key,
                    errors,
                    log_message=(
                        f"Failed to broadcast claim to master {fm.id} ({fm.telegram_id}) "
                        f"for booking #{booking.id}: {err}"
                    ),
                    log_level=log_level,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                    retry_delays=retry_delays,
                )
    finally:
        for chat_id, msg_id in pending_records:
            await record_booking_message(session, booking.id, chat_id, msg_id, "master_claim", commit=True)
    return errors


async def notify_assigned_master(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    is_auto: bool = False,
    record_card: bool = True,
    dedup_sent: bool = False,
    dedup_kinds: Sequence[str] = ("master_card",),
    skip_keys: set[Any] | None = None,
    handled_keys: set[str] | None = None,
    permanent_errors: list[str] | None = None,
    retry_delays: list[int] | None = None,
    log_level: int = logging.WARNING,
) -> list[str]:
    if not booking.master or not booking.master.telegram_id:
        return []
    delivery_key = f"master_card:{booking.master.telegram_id}"
    effective_skip: set[Any] = set(skip_keys or ())
    if is_delivery_handled(effective_skip, delivery_key, booking.master.telegram_id):
        return []
    if dedup_sent:
        sent_chats = await existing_card_chats(session, booking.id, dedup_kinds)
        if booking.master.telegram_id in sent_chats:
            return []
    try:
        can_decline = is_booking_declinable_now(booking)
        sent_msg = await send_telegram_message(
            bot,
            booking.master.telegram_id,
            master_assigned_card(booking, is_auto=is_auto, is_actionable=can_decline),
            reply_markup=(
                master_assigned_keyboard(booking.id, build_booking_version_token(booking))
                if can_decline
                else None
            ),
        )
        if handled_keys is not None:
            handled_keys.add(delivery_key)
        msg_id = getattr(sent_msg, "message_id", None)
        if record_card and isinstance(msg_id, int):
            await record_booking_message(
                session,
                booking.id,
                booking.master.telegram_id,
                msg_id,
                "master_card",
                commit=True,
            )
        return []
    except Exception as err:
        errors: list[str] = []
        _record_send_failure(
            err,
            f"master:{booking.master.telegram_id}:{err}",
            delivery_key,
            errors,
            log_message=f"Failed to notify assigned master for booking #{booking.id}: {err}",
            log_level=log_level,
            handled_keys=handled_keys,
            permanent_errors=permanent_errors,
            retry_delays=retry_delays,
        )
        return errors
