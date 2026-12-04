import html
import json
import logging
from datetime import timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import and_, or_, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.catalog_service import get_free_active_masters
from core.config import settings
from core.logger import setup_logger
from core.models import Booking, BookingMessage, Master, NotificationOutbox, utc_now
from ui.dashboards import (
    admin_booking_card,
    client_master_declined_message,
    get_booking_price,
    master_assigned_card,
    master_order_broadcast_card,
    notification_booking_cancelled,
    notification_booking_confirmed,
    notification_client_booking_created,
    notification_new_booking,
)
from ui.formatters import escape, format_date, format_money, format_time
from ui.keyboards import (
    admin_booking_keyboard,
    admin_notification_keyboard,
    client_reassign_choice_keyboard,
    master_assigned_keyboard,
    master_claim_keyboard,
)

logger = setup_logger("booking_notifier")

OUTBOX_LEASE_SECONDS = 90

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


def _is_permanent_telegram_error(err: Exception | str) -> bool:
    msg = str(err).lower()
    return any(marker in msg for marker in _PERMANENT_TG_ERROR_MARKERS)


def _master_claim_summary(booking: Booking) -> str:
    srv_name = escape(booking.service.name if booking.service else "Услуга")
    dur = booking.service.duration_minutes if booking.service else 60
    comment = escape(booking.comment) if booking.comment else "Без комментария"
    return (
        f" ├ Дата: {format_date(booking.booking_date)}\n"
        f" ├ Время: {format_time(booking.start_time)} — {format_time(booking.end_time)} ({dur} мин)\n"
        f" ├ Услуга: {srv_name}\n"
        f" ├ Стоимость: {format_money(get_booking_price(booking))}\n"
        f" ├ Клиент: {escape(booking.client_name)}\n"
        f" └ Пожелания: {comment}"
    )


def _format_booking_summary_fields(booking: Booking) -> Tuple[str, str, str, str, str]:
    master_name = html.escape(booking.master.full_name) if booking.master else "Мастер"
    client_name = html.escape(booking.client_user.full_name) if booking.client_user else html.escape(booking.client_name or "Клиент")
    client_phone = html.escape(booking.client_user.phone or "") if booking.client_user else html.escape(booking.client_phone or "")
    date_str = booking.booking_date.strftime("%d.%m.%Y")
    time_str = booking.start_time.strftime("%H:%M")
    return master_name, client_name, client_phone, date_str, time_str


async def _send_telegram_message(
    bot: Any,
    chat_id: int,
    text: str,
    *,
    reply_markup: Any = None,
    positional: bool = False,
) -> Any:
    kwargs: Dict[str, Any] = {"parse_mode": "HTML"}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if positional:
        return await bot.send_message(chat_id, text, **kwargs)
    return await bot.send_message(chat_id=chat_id, text=text, **kwargs)


async def _existing_card_chats(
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


async def _notify_admins(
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
    handled_chats: Optional[Set[int]] = None,
    permanent_errors: Optional[List[str]] = None,
) -> List[str]:
    errors: List[str] = []
    sent_chats = await _existing_card_chats(session, booking_id, record_kind) if dedup_sent else set()
    if skip_chats:
        sent_chats |= skip_chats
    for admin_id in settings.admin_telegram_ids:
        if exclude_telegram_id is not None and admin_id == exclude_telegram_id:
            continue
        if admin_id in sent_chats:
            continue
        try:
            sent_msg = await _send_telegram_message(
                bot,
                admin_id,
                text,
                reply_markup=reply_markup,
                positional=positional,
            )
            if handled_chats is not None:
                handled_chats.add(admin_id)
            msg_id = getattr(sent_msg, "message_id", None)
            if session is not None and booking_id is not None and record_kind and isinstance(msg_id, int):
                await record_booking_message(session, booking_id, admin_id, msg_id, record_kind)
        except Exception as err:
            err_entry = f"admin:{admin_id}:{err}"
            if _is_permanent_telegram_error(err):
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


async def _notify_client_message(
    bot: Any,
    booking: Booking,
    text: str,
    *,
    client_telegram_id: Optional[int] = None,
    reply_markup: Any = None,
    positional: bool = False,
    log_level: int = logging.WARNING,
    skip_chats: Optional[Set[int]] = None,
    handled_chats: Optional[Set[int]] = None,
    permanent_errors: Optional[List[str]] = None,
) -> List[str]:
    target_tg_id = client_telegram_id
    if target_tg_id is None and booking.client_user:
        target_tg_id = booking.client_user.telegram_id
    if not target_tg_id or target_tg_id <= 0:
        return []
    if skip_chats and target_tg_id in skip_chats:
        return []
    try:
        await _send_telegram_message(
            bot,
            target_tg_id,
            text,
            reply_markup=reply_markup,
            positional=positional,
        )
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
        if _is_permanent_telegram_error(err):
            if handled_chats is not None:
                handled_chats.add(target_tg_id)
            if permanent_errors is not None:
                permanent_errors.append(err_entry)
                return []
        return [err_entry]


async def _broadcast_to_free_masters(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    exclude_ids: Optional[List[int]] = None,
    free_masters: Optional[List[Any]] = None,
    log_level: int = logging.WARNING,
    dedup_sent: bool = False,
    skip_chats: Optional[Set[int]] = None,
    handled_chats: Optional[Set[int]] = None,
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
    sent_chats = await _existing_card_chats(session, booking.id, "master_claim") if dedup_sent else set()
    if skip_chats:
        sent_chats |= skip_chats
    claim_text = master_order_broadcast_card(booking)
    claim_kb = master_claim_keyboard(booking.id)
    for fm in masters:
        if not fm.telegram_id or fm.telegram_id in sent_chats:
            continue
        try:
            sent_msg = await _send_telegram_message(
                bot,
                fm.telegram_id,
                claim_text,
                reply_markup=claim_kb,
            )
            if handled_chats is not None:
                handled_chats.add(fm.telegram_id)
            msg_id = getattr(sent_msg, "message_id", None)
            if isinstance(msg_id, int):
                await record_booking_message(session, booking.id, fm.telegram_id, msg_id, "master_claim")
        except Exception as err:
            err_entry = f"master_broadcast:{fm.telegram_id}:{err}"
            if _is_permanent_telegram_error(err):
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


async def _notify_assigned_master(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    is_auto: bool = False,
    record_card: bool = True,
    dedup_sent: bool = False,
    skip_chats: Optional[Set[int]] = None,
    handled_chats: Optional[Set[int]] = None,
    permanent_errors: Optional[List[str]] = None,
    log_level: int = logging.WARNING,
) -> List[str]:
    if not booking.master or not booking.master.telegram_id:
        return []
    if skip_chats and booking.master.telegram_id in skip_chats:
        return []
    if dedup_sent:
        sent_chats = await _existing_card_chats(session, booking.id, "master_card")
        if booking.master.telegram_id in sent_chats:
            return []
    try:
        sent_msg = await _send_telegram_message(
            bot,
            booking.master.telegram_id,
            master_assigned_card(booking, is_auto=is_auto),
            reply_markup=master_assigned_keyboard(booking.id),
        )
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
        if _is_permanent_telegram_error(err):
            if handled_chats is not None:
                handled_chats.add(booking.master.telegram_id)
            if permanent_errors is not None:
                permanent_errors.append(err_entry)
                return []
        return [err_entry]


async def claim_outbox_entry(
    session: AsyncSession,
    outbox_id: int,
    *,
    lease_seconds: int = OUTBOX_LEASE_SECONDS,
) -> bool:
    """Atomically claim a pending or expired-processing NotificationOutbox row before Telegram I/O."""
    now = utc_now()
    lease_until = now + timedelta(seconds=lease_seconds)
    stmt = (
        update(NotificationOutbox)
        .where(
            NotificationOutbox.id == outbox_id,
            or_(
                and_(
                    NotificationOutbox.status == "pending",
                    or_(
                        NotificationOutbox.next_attempt_at.is_(None),
                        NotificationOutbox.next_attempt_at <= now,
                    ),
                ),
                and_(
                    NotificationOutbox.status == "processing",
                    or_(
                        NotificationOutbox.next_attempt_at.is_(None),
                        NotificationOutbox.next_attempt_at <= now,
                    ),
                ),
            ),
        )
        .values(status="processing", next_attempt_at=lease_until)
    )
    result = await session.execute(stmt)
    await session.commit()
    return result.rowcount == 1


async def _claim_outbox_if_needed(
    session: AsyncSession,
    outbox_id: Optional[int],
    already_claimed: bool,
) -> bool:
    if outbox_id is not None and not already_claimed:
        return await claim_outbox_entry(session, outbox_id)
    return True


async def enqueue_notification(
    session: AsyncSession,
    event_type: str,
    booking_id: int,
    payload: Optional[Dict[str, Any]] = None,
) -> NotificationOutbox:
    """Persist a pending notification event in the transactional outbox."""
    entry = NotificationOutbox(
        event_type=event_type,
        booking_id=booking_id,
        payload_json=json.dumps(payload or {}, ensure_ascii=False),
        status="pending",
    )
    session.add(entry)
    await session.commit()
    await session.refresh(entry)
    return entry


async def _sync_outbox_delivery(
    session: AsyncSession,
    booking_id: Optional[int],
    event_type: str,
    errors: List[str],
    *,
    outbox_id: Optional[int] = None,
    handled_chats: Optional[Set[int]] = None,
    permanent_errors: Optional[List[str]] = None,
    max_attempts: int = 10,
) -> None:
    if not booking_id and outbox_id is None:
        return
    if outbox_id is not None:
        row = (
            await session.execute(
                select(NotificationOutbox).where(NotificationOutbox.id == outbox_id)
            )
        ).scalar_one_or_none()
    else:
        row = (
            await session.execute(
                select(NotificationOutbox)
                .where(
                    NotificationOutbox.booking_id == booking_id,
                    NotificationOutbox.event_type == event_type,
                    NotificationOutbox.status == "pending",
                )
                .order_by(NotificationOutbox.id)
            )
        ).scalars().first()
    if row is None:
        return

    if handled_chats:
        try:
            payload = json.loads(row.payload_json or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except ValueError:
            payload = {}
        prev = {int(x) for x in payload.get("handled_chats", []) if isinstance(x, int)}
        payload["handled_chats"] = sorted(prev | handled_chats)
        row.payload_json = json.dumps(payload, ensure_ascii=False)

    now = utc_now()
    all_errors = list(errors) + list(permanent_errors or [])
    if not errors and not permanent_errors:
        row.status = "sent"
        row.sent_at = now
        row.next_attempt_at = None
        row.last_error = None
    elif not errors and permanent_errors:
        row.attempts = int(row.attempts or 0) + 1
        row.last_error = "; ".join(all_errors)[:500]
        row.status = "failed"
        row.next_attempt_at = None
    else:
        row.attempts = int(row.attempts or 0) + 1
        row.last_error = "; ".join(all_errors)[:500]
        if row.attempts >= max_attempts:
            row.status = "failed"
            row.next_attempt_at = None
        else:
            row.status = "pending"
            delay_s = min(300, 15 * (2 ** min(row.attempts, 5)))
            row.next_attempt_at = now + timedelta(seconds=delay_s)
    await session.commit()


async def notify_booking_created(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    client_telegram_id: Optional[int] = None,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    _already_claimed: bool = False,
) -> None:
    """Notify admins, target/free masters, and client about a newly created booking."""
    if not bot or not booking:
        return
    if not await _claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    handled_chats: Set[int] = set(skip_chats or ())
    client_user_loaded = "client_user" not in sa_inspect(booking).unloaded and booking.client_user is not None
    effective_client_tg_id = (
        booking.client_user.telegram_id
        if (client_user_loaded and booking.client_user.telegram_id)
        else client_telegram_id
    )
    try:
        errors.extend(
            await _notify_admins(
                bot,
                notification_new_booking(booking),
                reply_markup=admin_notification_keyboard(
                    booking.id,
                    client_telegram_id=effective_client_tg_id,
                ),
                session=session,
                booking_id=booking.id,
                record_kind="admin_card",
                dedup_sent=dedup_sent,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
        if booking.is_any_master:
            errors.extend(
                await _broadcast_to_free_masters(
                    session,
                    bot,
                    booking,
                    dedup_sent=dedup_sent,
                    skip_chats=skip_chats,
                    handled_chats=handled_chats,
                    permanent_errors=permanent_errors,
                )
            )
        else:
            errors.extend(
                await _notify_assigned_master(
                    session,
                    bot,
                    booking,
                    is_auto=False,
                    dedup_sent=dedup_sent,
                    skip_chats=skip_chats,
                    handled_chats=handled_chats,
                    permanent_errors=permanent_errors,
                )
            )

        errors.extend(
            await _notify_client_message(
                bot,
                booking,
                notification_client_booking_created(booking),
                client_telegram_id=client_telegram_id,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Notification error for created booking #{booking.id}: {err}")
    await _sync_outbox_delivery(
        session,
        booking.id,
        "booking_created",
        errors,
        outbox_id=outbox_id,
        handled_chats=handled_chats,
        permanent_errors=permanent_errors,
    )


async def notify_booking_confirmed(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    sync_cards: bool = True,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    _already_claimed: bool = False,
) -> None:
    """Sync tracked cards (if requested) and notify client about booking confirmation."""
    if not bot or not booking:
        return
    if not await _claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    handled_chats: Set[int] = set(skip_chats or ())
    permanent_errors: List[str] = []
    try:
        if sync_cards:
            await sync_booking_messages(session, bot, booking.id)
        errors.extend(
            await _notify_client_message(
                bot,
                booking,
                notification_booking_confirmed(booking),
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Confirmation notification error for booking #{booking.id}: {err}")
    await _sync_outbox_delivery(
        session,
        booking.id,
        "booking_confirmed",
        errors,
        outbox_id=outbox_id,
        handled_chats=handled_chats,
        permanent_errors=permanent_errors,
    )


async def notify_booking_cancelled(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    actor_role: str,
    alert_admins: bool = False,
    alert_client: bool = True,
    sync_cards: bool = True,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    _already_claimed: bool = False,
) -> None:
    """Sync tracked cards and alert admins/client about booking cancellation."""
    if not bot or not booking:
        return
    if not await _claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    if sync_cards:
        await sync_booking_messages(session, bot, booking.id)
    errors: List[str] = []
    permanent_errors: List[str] = []
    handled_chats: Set[int] = set(skip_chats or ())
    try:
        cancel_msg = notification_booking_cancelled(booking, actor_role)
        if alert_admins:
            errors.extend(
                await _notify_admins(
                    bot,
                    cancel_msg,
                    booking_id=booking.id,
                    skip_chats=skip_chats,
                    handled_chats=handled_chats,
                    permanent_errors=permanent_errors,
                )
            )
        if alert_client:
            errors.extend(
                await _notify_client_message(
                    bot,
                    booking,
                    cancel_msg,
                    skip_chats=skip_chats,
                    handled_chats=handled_chats,
                    permanent_errors=permanent_errors,
                )
            )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Cancellation notification error for booking #{booking.id}: {err}")
    await _sync_outbox_delivery(
        session,
        booking.id,
        "booking_cancelled",
        errors,
        outbox_id=outbox_id,
        handled_chats=handled_chats,
        permanent_errors=permanent_errors,
    )


async def notify_manual_booking_created(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    actor_admin_id: Optional[int] = None,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    _already_claimed: bool = False,
) -> None:
    """Notify peer admins and assigned master about an admin-created confirmed booking."""
    if not bot or not booking:
        return
    if not await _claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    handled_chats: Set[int] = set(skip_chats or ())
    try:
        errors.extend(
            await _notify_admins(
                bot,
                notification_booking_confirmed(booking),
                exclude_telegram_id=actor_admin_id,
                booking_id=booking.id,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
        errors.extend(
            await _notify_assigned_master(
                session,
                bot,
                booking,
                is_auto=False,
                dedup_sent=dedup_sent,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Failed to send admin/master manual booking notification: {err}")
    await _sync_outbox_delivery(
        session,
        booking.id,
        "manual_booking_created",
        errors,
        outbox_id=outbox_id,
        handled_chats=handled_chats,
        permanent_errors=permanent_errors,
    )


async def process_notification_outbox(
    session: AsyncSession,
    bot: Any,
    *,
    limit: int = 20,
) -> int:
    """Process pending and expired-lease outbox notifications."""
    if not bot:
        return 0
    now = utc_now()
    rows = list(
        (
            await session.execute(
                select(NotificationOutbox)
                .where(
                    or_(
                        and_(
                            NotificationOutbox.status == "pending",
                            or_(
                                NotificationOutbox.next_attempt_at.is_(None),
                                NotificationOutbox.next_attempt_at <= now,
                            ),
                        ),
                        and_(
                            NotificationOutbox.status == "processing",
                            or_(
                                NotificationOutbox.next_attempt_at.is_(None),
                                NotificationOutbox.next_attempt_at <= now,
                            ),
                        ),
                    )
                )
                .order_by(NotificationOutbox.id)
                .limit(limit)
            )
        ).scalars().all()
    )
    processed = 0
    for entry in rows:
        if not await claim_outbox_entry(session, entry.id):
            continue

        booking = (
            await session.execute(
                select(Booking)
                .options(
                    selectinload(Booking.client_user),
                    selectinload(Booking.master),
                    selectinload(Booking.service),
                )
                .where(Booking.id == entry.booking_id)
            )
        ).scalar_one_or_none()
        if booking is None:
            entry.status = "failed"
            entry.next_attempt_at = None
            entry.last_error = "Booking record not found"
            await session.commit()
            continue

        try:
            payload = json.loads(entry.payload_json or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except ValueError:
            payload = {}

        skip_chats = {int(x) for x in payload.get("handled_chats", []) if isinstance(x, int)}

        if entry.event_type == "booking_created":
            await notify_booking_created(
                session,
                bot,
                booking,
                client_telegram_id=payload.get("client_telegram_id"),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "manual_booking_created":
            await notify_manual_booking_created(
                session,
                bot,
                booking,
                actor_admin_id=payload.get("actor_admin_id"),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_confirmed":
            await notify_booking_confirmed(
                session,
                bot,
                booking,
                sync_cards=bool(payload.get("sync_cards", False)),
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_cancelled":
            await notify_booking_cancelled(
                session,
                bot,
                booking,
                actor_role=payload.get("actor_role", "client"),
                alert_admins=bool(payload.get("alert_admins", True)),
                alert_client=bool(payload.get("alert_client", True)),
                sync_cards=bool(payload.get("sync_cards", False)),
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_reassigned":
            await notify_booking_reassigned(
                session,
                bot,
                booking,
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_completed":
            await notify_booking_completed(
                session,
                bot,
                booking,
                sync_cards=bool(payload.get("sync_cards", True)),
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_claimed":
            await notify_master_claimed(
                session,
                bot,
                booking,
                claimer_telegram_id=int(payload.get("claimer_telegram_id") or 0),
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_declined":
            await notify_master_declined(
                session,
                bot,
                booking,
                flow_status=str(payload.get("flow_status") or ""),
                master_name=str(payload.get("master_name") or "Мастер"),
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "client_accepted_any_master":
            await notify_client_accepted_any_master(
                session,
                bot,
                booking,
                exclude_ids=payload.get("exclude_ids"),
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_awaiting_broadcast":
            await notify_booking_awaiting_broadcast(
                session,
                bot,
                booking,
                exclude_ids=payload.get("exclude_ids"),
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_auto_assigned":
            await notify_booking_auto_assigned(
                session,
                bot,
                booking,
                client_telegram_id=payload.get("client_telegram_id"),
                master_name=payload.get("master_name"),
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_expired_cancelled":
            await notify_booking_expired_cancelled(
                session,
                bot,
                booking,
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        else:
            entry.status = "failed"
            entry.next_attempt_at = None
            entry.last_error = f"Unknown event_type: {entry.event_type}"
            await session.commit()
        processed += 1
    return processed


async def notify_booking_reassigned(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    _already_claimed: bool = False,
) -> None:
    """Notify newly assigned master, client, and sync existing booking cards."""
    if not bot or not booking:
        return
    if not await _claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    handled_chats: Set[int] = set(skip_chats or ())
    try:
        errors.extend(
            await _notify_assigned_master(
                session,
                bot,
                booking,
                is_auto=False,
                dedup_sent=dedup_sent,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
        errors.extend(
            await _notify_client_message(
                bot,
                booking,
                notification_booking_confirmed(booking),
                positional=True,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
        if sync_cards:
            await sync_booking_messages(session, bot, booking.id)
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Reassignment notification error for booking #{booking.id}: {err}")
    await _sync_outbox_delivery(
        session,
        booking.id,
        "booking_reassigned",
        errors,
        outbox_id=outbox_id,
        handled_chats=handled_chats,
        permanent_errors=permanent_errors,
    )


async def notify_booking_completed(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    sync_cards: bool = True,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    _already_claimed: bool = False,
) -> None:
    """Sync tracked booking cards when a booking is marked as completed."""
    if not bot or not booking:
        return
    if not await _claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    handled_chats: Set[int] = set(skip_chats or ())
    permanent_errors: List[str] = []
    try:
        if sync_cards:
            await sync_booking_messages(session, bot, booking.id)
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Completion card sync error for booking #{booking.id}: {err}")
    await _sync_outbox_delivery(
        session,
        booking.id,
        "booking_completed",
        errors,
        outbox_id=outbox_id,
        handled_chats=handled_chats,
        permanent_errors=permanent_errors,
    )


async def notify_client_accepted_any_master(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    exclude_ids: Optional[List[int]] = None,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    _already_claimed: bool = False,
) -> None:
    """Sync cards and broadcast open booking to remaining free masters."""
    if not bot or not booking:
        return
    if not await _claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    handled_chats: Set[int] = set(skip_chats or ())
    try:
        if sync_cards:
            await sync_booking_messages(session, bot, booking.id)
        declined_ids = (
            list(exclude_ids)
            if exclude_ids is not None
            else [int(x) for x in (booking.declined_master_ids or "").split(",") if x.strip().isdigit()]
        )
        errors.extend(
            await _broadcast_to_free_masters(
                session,
                bot,
                booking,
                exclude_ids=declined_ids,
                dedup_sent=dedup_sent,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Client-accept-any notification error for booking #{booking.id}: {err}")
    await _sync_outbox_delivery(
        session,
        booking.id,
        "client_accepted_any_master",
        errors,
        outbox_id=outbox_id,
        handled_chats=handled_chats,
        permanent_errors=permanent_errors,
    )


async def notify_master_claimed(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    claimer_telegram_id: int = 0,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    _already_claimed: bool = False,
) -> None:
    """Notify client and peer admins when a master claims a broadcast booking."""
    if not bot or not booking:
        return
    if not await _claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    handled_chats: Set[int] = set(skip_chats or ())
    try:
        errors.extend(
            await _notify_client_message(
                bot,
                booking,
                notification_booking_confirmed(booking),
                positional=True,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
        master_name, client_name, client_phone, date_str, time_str = _format_booking_summary_fields(booking)
        errors.extend(
            await _notify_admins(
                bot,
                (
                    f"<b>Заказ #{booking.id} взят мастером!</b>\n\n"
                    f"Мастер: {master_name}\n"
                    f"Клиент: {client_name} ({client_phone})\n"
                    f"Дата: {date_str} {time_str}"
                ),
                exclude_telegram_id=claimer_telegram_id or None,
                booking_id=booking.id,
                positional=True,
                dedup_sent=dedup_sent,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
        if sync_cards:
            await sync_booking_messages(session, bot, booking.id)
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Master claim notification error for booking #{booking.id}: {err}")
    await _sync_outbox_delivery(
        session,
        booking.id,
        "booking_claimed",
        errors,
        outbox_id=outbox_id,
        handled_chats=handled_chats,
        permanent_errors=permanent_errors,
    )


async def notify_master_declined(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    flow_status: str,
    master_name: str,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    _already_claimed: bool = False,
) -> None:
    """Dispatch notifications for declined_specific, declined_any, and all_declined flows."""
    if not bot or not booking:
        return
    if not await _claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    handled_chats: Set[int] = set(skip_chats or ())
    try:
        _, client_name, _, date_str, time_str = _format_booking_summary_fields(booking)

        if flow_status == "declined_specific":
            errors.extend(
                await _notify_client_message(
                    bot,
                    booking,
                    client_master_declined_message(booking, master_name),
                    reply_markup=client_reassign_choice_keyboard(booking.id),
                    skip_chats=skip_chats,
                    handled_chats=handled_chats,
                    permanent_errors=permanent_errors,
                )
            )
            errors.extend(
                await _notify_admins(
                    bot,
                    (
                        f"<b>Мастер отказался от заказа #{booking.id}!</b>\n\n"
                        f"Мастер: {html.escape(master_name)}\n"
                        f"Клиент: {client_name}\n"
                        f"Клиенту предложено выбрать другого мастера (ожидание 10 мин)."
                    ),
                    booking_id=booking.id,
                    positional=True,
                    dedup_sent=dedup_sent,
                    skip_chats=skip_chats,
                    handled_chats=handled_chats,
                    permanent_errors=permanent_errors,
                )
            )
        elif flow_status == "declined_any":
            declined_ids = [
                int(x) for x in (booking.declined_master_ids or "").split(",") if x.strip().isdigit()
            ]
            errors.extend(
                await _broadcast_to_free_masters(
                    session,
                    bot,
                    booking,
                    exclude_ids=declined_ids,
                    dedup_sent=True,
                    skip_chats=skip_chats,
                    handled_chats=handled_chats,
                    permanent_errors=permanent_errors,
                )
            )
        elif flow_status == "all_declined":
            errors.extend(
                await _notify_client_message(
                    bot,
                    booking,
                    notification_booking_cancelled(booking, "admin"),
                    positional=True,
                    skip_chats=skip_chats,
                    handled_chats=handled_chats,
                    permanent_errors=permanent_errors,
                )
            )
            errors.extend(
                await _notify_admins(
                    bot,
                    (
                        f"<b>Все мастера отклонили заказ #{booking.id}!</b>\n\n"
                        f"Клиент: {client_name}\n"
                        f"Дата: {date_str} {time_str}\n"
                        f"Свободных мастеров не осталось, заявка отменена. Свяжитесь с клиентом при необходимости: /booking_{booking.id}"
                    ),
                    booking_id=booking.id,
                    positional=True,
                    dedup_sent=dedup_sent,
                    skip_chats=skip_chats,
                    handled_chats=handled_chats,
                    permanent_errors=permanent_errors,
                )
            )

        if sync_cards:
            await sync_booking_messages(session, bot, booking.id)
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Master decline notification error for booking #{booking.id}: {err}")
    await _sync_outbox_delivery(
        session,
        booking.id,
        "booking_declined",
        errors,
        outbox_id=outbox_id,
        handled_chats=handled_chats,
        permanent_errors=permanent_errors,
    )


async def notify_booking_awaiting_broadcast(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    free_masters: Optional[List[Any]] = None,
    exclude_ids: Optional[List[int]] = None,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    _already_claimed: bool = False,
) -> None:
    """Sync cards and broadcast an expired awaiting_client_choice booking to free masters."""
    if not bot or not booking:
        return
    if not await _claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    handled_chats: Set[int] = set(skip_chats or ())
    try:
        if sync_cards:
            try:
                await sync_booking_messages(session, bot, booking.id)
            except Exception as e:
                logger.error(f"Failed to sync booking messages for #{booking.id}: {e}", exc_info=True)
        declined_ids = (
            list(exclude_ids)
            if exclude_ids is not None
            else [int(x) for x in (booking.declined_master_ids or "").split(",") if x.strip().isdigit()]
        )
        errors.extend(
            await _broadcast_to_free_masters(
                session,
                bot,
                booking,
                exclude_ids=declined_ids,
                free_masters=free_masters,
                log_level=logging.ERROR,
                dedup_sent=dedup_sent,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.error(f"Expired awaiting broadcast error for booking #{booking.id}: {err}", exc_info=True)
    await _sync_outbox_delivery(
        session,
        booking.id,
        "booking_awaiting_broadcast",
        errors,
        outbox_id=outbox_id,
        handled_chats=handled_chats,
        permanent_errors=permanent_errors,
    )


async def notify_booking_auto_assigned(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    best_master: Any = None,
    client_telegram_id: Optional[int] = None,
    master_name: Optional[str] = None,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    _already_claimed: bool = False,
) -> None:
    """Notify auto-assigned master, client, and admins upon assignment timeout."""
    if not bot or not booking:
        return
    if not await _claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    handled_chats: Set[int] = set(skip_chats or ())
    try:
        if sync_cards:
            try:
                await sync_booking_messages(session, bot, booking.id)
            except Exception as e:
                logger.error(f"Failed to sync booking messages for #{booking.id}: {e}", exc_info=True)
        if best_master is not None and booking.master is None:
            booking.master = best_master
        resolved_master = best_master or booking.master
        resolved_master_name = (
            resolved_master.full_name
            if resolved_master is not None
            else (master_name or "Мастер")
        )
        errors.extend(
            await _notify_assigned_master(
                session,
                bot,
                booking,
                is_auto=True,
                dedup_sent=dedup_sent,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
                log_level=logging.ERROR,
            )
        )
        errors.extend(
            await _notify_client_message(
                bot,
                booking,
                notification_booking_confirmed(booking),
                client_telegram_id=client_telegram_id,
                positional=True,
                log_level=logging.ERROR,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
        errors.extend(
            await _notify_admins(
                bot,
                f"<b>Внимание:</b> Заявка #{booking.id} автоматически закреплена за мастером <b>{html.escape(resolved_master_name)}</b> (по истечении времени ожидания).",
                booking_id=booking.id,
                positional=True,
                log_level=logging.ERROR,
                dedup_sent=dedup_sent,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.error(f"Auto-assignment notification error for booking #{booking.id}: {err}", exc_info=True)
    await _sync_outbox_delivery(
        session,
        booking.id,
        "booking_auto_assigned",
        errors,
        outbox_id=outbox_id,
        handled_chats=handled_chats,
        permanent_errors=permanent_errors,
    )


async def notify_booking_expired_cancelled(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    _already_claimed: bool = False,
) -> None:
    """Notify client and admins when an expired booking is cancelled."""
    if not bot or not booking:
        return
    if not await _claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    handled_chats: Set[int] = set(skip_chats or ())
    try:
        if sync_cards:
            try:
                await sync_booking_messages(session, bot, booking.id)
            except Exception as e:
                logger.error(f"Failed to sync booking messages for #{booking.id}: {e}", exc_info=True)
        errors.extend(
            await _notify_client_message(
                bot,
                booking,
                notification_booking_cancelled(booking, "admin"),
                positional=True,
                log_level=logging.ERROR,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
        errors.extend(
            await _notify_admins(
                bot,
                f"<b>Заявка #{booking.id} отменена (истёк срок ожидания назначения)!</b>\n\nНи один мастер не взял заказ в установленный срок. Время освобождено для других клиентов. Карточка: /booking_{booking.id}",
                booking_id=booking.id,
                positional=True,
                log_level=logging.ERROR,
                dedup_sent=dedup_sent,
                skip_chats=skip_chats,
                handled_chats=handled_chats,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.error(f"Expired cancellation notification error for booking #{booking.id}: {err}", exc_info=True)
    await _sync_outbox_delivery(
        session,
        booking.id,
        "booking_expired_cancelled",
        errors,
        outbox_id=outbox_id,
        handled_chats=handled_chats,
        permanent_errors=permanent_errors,
    )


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


async def sync_booking_messages(
    session: AsyncSession,
    bot: Any,
    booking_id: int,
) -> None:
    if not bot:
        return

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
        return

    msgs_res = await session.execute(
        select(BookingMessage).where(BookingMessage.booking_id == booking_id)
    )
    tracked_msgs = list(msgs_res.scalars().all())
    if not tracked_msgs:
        return

    status_titles = {
        "confirmed": f"<b>Заявка #{booking.id} подтверждена!</b>",
        "completed": f"<b>Визит #{booking.id} успешно завершён и оплачен!</b>",
        "cancelled_by_admin": f"<b>Заявка #{booking.id} отменена администратором</b>",
        "cancelled_by_client": f"<b>Заявка #{booking.id} отменена клиентом</b>",
        "awaiting_client_choice": f"<b>Заявка #{booking.id} ожидает решения клиента</b>",
        "pending": f"<b>НОВАЯ ЗАЯВКА НА ЗАПИСЬ #{booking.id}</b>",
    }
    header = status_titles.get(booking.status, f"<b>КАРТОЧКА ЗАПИСИ #{booking.id}</b>")
    card_text = f"{header}\n\n{admin_booking_card(booking)}"
    claim_summary = _master_claim_summary(booking)

    declined_ids = [
        int(x) for x in (booking.declined_master_ids or "").split(",") if x.strip().isdigit()
    ]
    declined_tg_ids: Set[int] = set()
    if declined_ids:
        declined_res = await session.execute(
            select(Master.telegram_id).where(Master.id.in_(declined_ids), Master.telegram_id.is_not(None))
        )
        declined_tg_ids = {int(tid) for tid in declined_res.scalars().all()}

    for tm in tracked_msgs:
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
                kb = master_assigned_keyboard(booking.id) if is_assigned and is_actionable else None
                title = header
                if not is_assigned and is_actionable:
                    title = f"<b>Заявка #{booking.id} переназначена другому мастеру</b>"
                await bot.edit_message_text(
                    chat_id=tm.chat_id,
                    message_id=tm.message_id,
                    text=f"{title}\n\n{admin_booking_card(booking)}",
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            elif tm.kind == "master_claim":
                if booking.status == "confirmed":
                    if booking.master and booking.master.telegram_id == tm.chat_id:
                        assigned_text = (
                            f"<b>ВЫ ЗАКРЕПЛЕНЫ ЗА ЗАКАЗОМ #{booking.id}</b>\n\n"
                            f"{admin_booking_card(booking)}"
                        )
                        kb = master_assigned_keyboard(booking.id)
                        await bot.edit_message_text(
                            chat_id=tm.chat_id,
                            message_id=tm.message_id,
                            text=assigned_text,
                            reply_markup=kb,
                            parse_mode="HTML",
                        )
                    else:
                        m_name = html.escape(booking.master.full_name) if booking.master else "другим мастером"
                        claimed_text = (
                            f"<b>ЗАКАЗ #{booking.id} УЖЕ ПРИНЯТ</b>\n\n"
                            f"Заказ закреплён за мастером: <b>{m_name}</b>\n\n"
                            f"{claim_summary}"
                        )
                        await bot.edit_message_text(
                            chat_id=tm.chat_id,
                            message_id=tm.message_id,
                            text=claimed_text,
                            reply_markup=None,
                            parse_mode="HTML",
                        )
                elif booking.status in ("cancelled_by_admin", "cancelled_by_client"):
                    cancel_text = f"<b>ЗАКАЗ #{booking.id} ОТМЕНЕН</b>\n\n{claim_summary}"
                    await bot.edit_message_text(
                        chat_id=tm.chat_id,
                        message_id=tm.message_id,
                        text=cancel_text,
                        reply_markup=None,
                        parse_mode="HTML",
                    )
                elif booking.status == "awaiting_client_choice":
                    await_text = (
                        f"<b>ЗАКАЗ #{booking.id} ОЖИДАЕТ РЕШЕНИЯ КЛИЕНТА</b>\n\n"
                        f"Клиенту предложен выбор другого мастера.\n\n"
                        f"{claim_summary}"
                    )
                    await bot.edit_message_text(
                        chat_id=tm.chat_id,
                        message_id=tm.message_id,
                        text=await_text,
                        reply_markup=None,
                        parse_mode="HTML",
                    )
                elif booking.status == "completed":
                    done_text = f"<b>ЗАКАЗ #{booking.id} ЗАВЕРШЕН</b>\n\n{claim_summary}"
                    await bot.edit_message_text(
                        chat_id=tm.chat_id,
                        message_id=tm.message_id,
                        text=done_text,
                        reply_markup=None,
                        parse_mode="HTML",
                    )
                else:
                    # Still pending
                    claim_text = f"<b>СВОБОДНЫЙ ЗАКАЗ #{booking.id}</b>\n\n{claim_summary}"
                    kb = master_claim_keyboard(booking.id)
                    await bot.edit_message_text(
                        chat_id=tm.chat_id,
                        message_id=tm.message_id,
                        text=claim_text,
                        reply_markup=kb,
                        parse_mode="HTML",
                    )
        except Exception as e:
            logger.debug(f"Could not sync booking message {tm.message_id} in chat {tm.chat_id}: {e}")


async def dispatch_expired_booking_notifications(
    session: AsyncSession,
    bot: Any,
    notifications_to_send: List[Tuple[str, Dict[str, Any]]],
) -> None:
    if not bot or not notifications_to_send:
        return

    for action_type, payload in notifications_to_send:
        booking_id = payload["booking_id"]
        outbox_id = payload.get("outbox_id")
        res_b = await session.execute(
            select(Booking)
            .options(
                selectinload(Booking.client_user),
                selectinload(Booking.master),
                selectinload(Booking.service),
            )
            .where(Booking.id == booking_id)
        )
        b = res_b.scalar_one_or_none()
        if not b:
            continue

        if action_type in ("awaiting_broadcast", "booking_awaiting_broadcast"):
            await notify_booking_awaiting_broadcast(
                session,
                bot,
                b,
                free_masters=payload.get("other_free"),
                exclude_ids=payload.get("exclude_ids"),
                outbox_id=outbox_id,
            )
        elif action_type in ("auto_assigned", "booking_auto_assigned"):
            await notify_booking_auto_assigned(
                session,
                bot,
                b,
                best_master=payload.get("best_master"),
                client_telegram_id=payload.get("client_telegram_id"),
                outbox_id=outbox_id,
            )
        elif action_type in ("unassigned_alert", "booking_expired_cancelled"):
            await notify_booking_expired_cancelled(
                session,
                bot,
                b,
                outbox_id=outbox_id,
            )
