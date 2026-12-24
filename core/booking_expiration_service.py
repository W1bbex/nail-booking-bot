from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from core.booking_deadlines import (
    calculate_assignment_deadline,
    current_salon_tz_name,
    format_utc_iso,
    is_deadline_expired,
    next_confirmed_at,
    parse_declined_master_ids,
)
from core.booking_guards import add_outbox_event, get_booking_with_relations
from core.config import get_salon_now, get_salon_timezone, settings
from core.db_transactions import serializable_write
from core.logger import setup_logger
from core.models import Booking, Master
from core.schedule_service import get_free_active_masters

logger = setup_logger("booking_expiration_service")


async def _evaluate_expired_booking_candidates(
    session: AsyncSession,
    booking: Booking,
    *,
    now_m: datetime,
    allow_master_search: bool = True,
) -> tuple[bool, list[int], list[Master], datetime]:
    """Compute visit start flag, declined masters, free alternatives, and refreshed clock."""
    visit_started = is_deadline_expired(
        datetime.combine(booking.booking_date, booking.start_time), None, now_salon=now_m
    )
    cur_declined = parse_declined_master_ids(booking.declined_master_ids)
    other_free = (
        []
        if (visit_started or not allow_master_search)
        else await get_free_active_masters(
            session,
            booking.booking_date,
            booking.start_time,
            booking.end_time,
            exclude_ids=cur_declined,
            exclude_booking_id=booking.id,
        )
    )
    fresh_now = get_salon_now()
    visit_started = is_deadline_expired(
        datetime.combine(booking.booking_date, booking.start_time), None, now_salon=fresh_now
    )
    return visit_started, cur_declined, other_free, fresh_now


def _build_expiration_notification(
    has_bot: bool,
    event_type: str,
    payload: dict[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    return (event_type, payload) if has_bot else None


async def _process_expired_awaiting_booking(
    session: AsyncSession,
    booking: Booking,
    *,
    now_m: datetime,
    has_bot: bool,
) -> tuple[bool, tuple[str, dict[str, Any]] | None]:
    booking_id = booking.id
    try:
        visit_started, cur_declined, other_free, fresh_now = await _evaluate_expired_booking_candidates(
            session, booking, now_m=now_m, allow_master_search=True
        )
        if not visit_started and other_free:
            booking.is_any_master = True
            booking.status = "pending"
            booking.client_reassign_deadline = None
            booking.assignment_deadline, booking.deadline_tz = calculate_assignment_deadline(
                booking.booking_date, booking.start_time, now_salon=fresh_now
            )
            booking.master_id = other_free[0].id
            booking.master = other_free[0]
            outbox_entry = add_outbox_event(
                session,
                "booking_awaiting_broadcast",
                booking.id,
                {"exclude_ids": cur_declined, "sync_cards": True},
            )
            await session.commit()
            logger.info(f"Booking #{booking.id} client reassign deadline expired -> switched to pending broadcast")
            return True, _build_expiration_notification(
                has_bot,
                "booking_awaiting_broadcast",
                {"booking_id": booking.id, "outbox_id": outbox_entry.id, "exclude_ids": cur_declined},
            )

        booking.status = "cancelled_by_admin"
        booking.client_reassign_deadline = None
        booking.assignment_deadline = None
        booking.deadline_tz = None
        outbox_entry = add_outbox_event(
            session,
            "booking_expired_cancelled",
            booking.id,
            {"sync_cards": True},
        )
        await session.commit()
        logger.warning(
            f"Booking #{booking.id} client reassign deadline expired "
            f"({'visit already started' if visit_started else 'with no free masters'}). Status: cancelled_by_admin."
        )
        return True, _build_expiration_notification(
            has_bot,
            "booking_expired_cancelled",
            {"booking_id": booking.id, "outbox_id": outbox_entry.id},
        )
    except SQLAlchemyError as db_err:
        await session.rollback()
        logger.error(f"Failed to process expired awaiting_client_choice booking #{booking_id}: {db_err}", exc_info=True)
        return False, None


async def _process_expired_pending_booking(
    session: AsyncSession,
    booking: Booking,
    *,
    now_m: datetime,
    auto_assign_enabled: bool,
    has_bot: bool,
) -> tuple[bool, tuple[str, dict[str, Any]] | None]:
    booking_id = booking.id
    try:
        visit_started, cur_declined, other_free, _fresh_now = await _evaluate_expired_booking_candidates(
            session, booking, now_m=now_m, allow_master_search=auto_assign_enabled
        )

        if not visit_started and auto_assign_enabled and other_free:
            best_master = other_free[0]
            confirmed_at = next_confirmed_at(booking.confirmed_at)
            booking.master_id = best_master.id
            booking.master = best_master
            booking.status = "confirmed"
            booking.confirmed_at = confirmed_at
            booking.assignment_deadline = None
            booking.deadline_tz = None
            client_tg_id = booking.client_user.telegram_id if booking.client_user else None
            outbox_entry = add_outbox_event(
                session,
                "booking_auto_assigned",
                booking.id,
                {
                    "client_telegram_id": client_tg_id,
                    "master_id": best_master.id,
                    "master_name": best_master.full_name,
                    "confirmed_at": format_utc_iso(confirmed_at),
                    "sync_cards": True,
                },
            )
            await session.commit()
            logger.info(f"Booking #{booking.id} auto-assigned to master {best_master.full_name} upon timeout")
            return True, _build_expiration_notification(
                has_bot,
                "booking_auto_assigned",
                {
                    "booking_id": booking.id,
                    "outbox_id": outbox_entry.id,
                    "master_name": best_master.full_name,
                    "client_telegram_id": client_tg_id,
                },
            )

        booking.status = "cancelled_by_admin"
        booking.assignment_deadline = None
        booking.deadline_tz = None
        outbox_entry = add_outbox_event(
            session,
            "booking_expired_cancelled",
            booking.id,
            {"sync_cards": True},
        )
        await session.commit()
        logger.warning(
            f"Booking #{booking.id} expired "
            f"({'after visit start' if visit_started else 'without auto-assignment'}). Cancelled and alerting owners."
        )
        return True, _build_expiration_notification(
            has_bot,
            "booking_expired_cancelled",
            {"booking_id": booking.id, "outbox_id": outbox_entry.id},
        )
    except SQLAlchemyError as db_err:
        await session.rollback()
        logger.error(f"Failed to process expired pending booking #{booking_id}: {db_err}", exc_info=True)
        return False, None


def _wall_candidate_ceiling(now: datetime, salon_zone: str) -> datetime:
    """Bound wall-time candidates; the per-booking UTC check decides actual expiry."""
    wall = now.replace(tzinfo=None)
    if not wall.fold:
        return wall
    zone = get_salon_timezone(salon_zone)
    first = wall.replace(tzinfo=zone, fold=0).utcoffset()
    second = wall.replace(tzinfo=zone, fold=1).utcoffset()
    if first is not None and second is not None and first > second:
        return wall + (first - second)
    return wall


def _deadline_candidates(
    column: InstrumentedAttribute[datetime | None], now: datetime, salon_zone: str, ceiling: datetime
) -> ColumnElement[bool]:
    local_now = now if now.tzinfo is not None else now.replace(tzinfo=get_salon_timezone(salon_zone))
    utc_now = local_now.astimezone(UTC).replace(tzinfo=None)
    return and_(
        column.is_not(None),
        or_(
            and_(or_(Booking.deadline_tz.is_(None), Booking.deadline_tz == salon_zone), column <= ceiling),
            and_(Booking.deadline_tz == "UTC", column <= utc_now),
            and_(Booking.deadline_tz != salon_zone, Booking.deadline_tz != "UTC"),
        ),
    )


class ExpiredNotificationDispatcher(Protocol):
    async def __call__(
        self,
        session: AsyncSession,
        bot: Any,
        notifications: list[tuple[str, dict[str, Any]]],
        /,
    ) -> Any: ...


async def _expire_awaiting_candidates(
    session: AsyncSession,
    cur_tz: str,
    *,
    has_bot: bool,
) -> tuple[int, list[tuple[str, dict[str, Any]]]]:
    now_m = get_salon_now()
    ceiling = _wall_candidate_ceiling(now_m, cur_tz)
    awaiting_ids = list(
        (
            await session.execute(
                select(Booking.id).where(
                    Booking.status == "awaiting_client_choice",
                    _deadline_candidates(Booking.client_reassign_deadline, now_m, cur_tz, ceiling),
                )
            )
        ).scalars().all()
    )
    processed = 0
    notifications: list[tuple[str, dict[str, Any]]] = []
    for booking_id in awaiting_ids:
        async with serializable_write(session, exclusive=True):
            cur_now = get_salon_now()
            b = await get_booking_with_relations(session, booking_id, refresh=True)
            if (
                b is None
                or b.status != "awaiting_client_choice"
                or not is_deadline_expired(
                    b.client_reassign_deadline, b.deadline_tz, now_salon=cur_now
                )
            ):
                continue
            changed, notif = await _process_expired_awaiting_booking(
                session, b, now_m=cur_now, has_bot=has_bot
            )
            if changed:
                processed += 1
            if notif is not None:
                notifications.append(notif)
    return processed, notifications


async def _expire_pending_candidates(
    session: AsyncSession,
    cur_tz: str,
    *,
    has_bot: bool,
) -> tuple[int, list[tuple[str, dict[str, Any]]]]:
    now_m = get_salon_now()
    ceiling = _wall_candidate_ceiling(now_m, cur_tz)
    pending_ids = list(
        (
            await session.execute(
                select(Booking.id).where(
                    Booking.status == "pending",
                    or_(
                        _deadline_candidates(Booking.assignment_deadline, now_m, cur_tz, ceiling),
                        Booking.booking_date < ceiling.date(),
                        and_(
                            Booking.booking_date == ceiling.date(),
                            Booking.start_time <= ceiling.time(),
                        ),
                    ),
                )
            )
        ).scalars().all()
    )
    auto_assign_enabled = bool(settings.salon.get("auto_assign_on_timeout", True))
    processed = 0
    notifications: list[tuple[str, dict[str, Any]]] = []
    for booking_id in pending_ids:
        async with serializable_write(session, exclusive=True):
            cur_now = get_salon_now()
            b = await get_booking_with_relations(session, booking_id, refresh=True)
            if b is None or b.status != "pending":
                continue
            visit_started = is_deadline_expired(
                datetime.combine(b.booking_date, b.start_time), None, now_salon=cur_now
            )
            if not visit_started and not is_deadline_expired(
                b.assignment_deadline, b.deadline_tz, now_salon=cur_now
            ):
                continue
            changed, notif = await _process_expired_pending_booking(
                session,
                b,
                now_m=cur_now,
                auto_assign_enabled=auto_assign_enabled,
                has_bot=has_bot,
            )
            if changed:
                processed += 1
            if notif is not None:
                notifications.append(notif)
    return processed, notifications


async def process_expired_bookings(
    session: AsyncSession,
    bot: Any,
    *,
    notification_dispatcher: ExpiredNotificationDispatcher | None = None,
) -> int:
    has_bot = bool(bot)
    cur_tz = current_salon_tz_name()
    awaiting_count, awaiting_notifs = await _expire_awaiting_candidates(
        session, cur_tz, has_bot=has_bot
    )
    pending_count, pending_notifs = await _expire_pending_candidates(
        session, cur_tz, has_bot=has_bot
    )
    processed_count = awaiting_count + pending_count
    notifications_to_send = awaiting_notifs + pending_notifs

    # Network I/O is performed completely outside booking_lock to prevent blocking concurrent bookings
    if bot and notifications_to_send and notification_dispatcher is not None:
        await notification_dispatcher(session, bot, notifications_to_send)
    elif bot and notifications_to_send:
        logger.warning(
            "Expired booking notifications skipped inline because no notification_dispatcher was provided"
        )

    return processed_count
