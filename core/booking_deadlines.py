"""Timezone-aware deadline calculation, comparison, and rebase utilities."""
from datetime import date, datetime, time, timedelta, timezone
from typing import List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import (
    convert_salon_naive_datetime,
    get_salon_now,
    get_salon_timezone,
    salon_local_to_utc,
    settings,
)
from core.db_transactions import serializable_write
from core.models import Booking


def current_salon_tz_name() -> str:
    return str(settings.salon.get("timezone") or "Europe/Moscow")


def normalize_utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def next_confirmed_at(previous: Optional[datetime]) -> datetime:
    now_utc = datetime.now(timezone.utc)
    if previous is not None:
        prev_naive = normalize_utc_datetime(previous)
        now_naive = normalize_utc_datetime(now_utc)
        if now_naive <= prev_naive:
            return (prev_naive + timedelta(microseconds=1)).replace(tzinfo=timezone.utc)
    return now_utc


def format_utc_iso(value: datetime) -> str:
    return normalize_utc_datetime(value).isoformat(timespec="microseconds")


def parse_declined_master_ids(raw: Optional[str]) -> List[int]:
    return [int(x) for x in (raw or "").split(",") if x.strip().isdigit()]


def is_deadline_expired(
    deadline: Optional[datetime],
    deadline_tz: Optional[str],
    now_salon: Optional[datetime] = None,
) -> bool:
    """Compare a stored naive salon-local deadline against current time, handling timezone shifts."""
    if deadline is None:
        return False
    cur_tz = current_salon_tz_name()
    cur_now = now_salon or get_salon_now()
    if cur_now.tzinfo is None:
        cur_now = cur_now.replace(tzinfo=get_salon_timezone(cur_tz))
    anchored = deadline
    if anchored.tzinfo is None:
        anchored = anchored.replace(tzinfo=get_salon_timezone(deadline_tz or cur_tz))
    return anchored.astimezone(timezone.utc) <= cur_now.astimezone(timezone.utc)


def store_elapsed_deadline(
    now_salon: datetime, minutes: int, *, latest: Optional[datetime] = None
) -> Tuple[datetime, str]:
    tz_name = current_salon_tz_name()
    tz = get_salon_timezone(tz_name)
    now = now_salon if now_salon.tzinfo is not None else now_salon.replace(tzinfo=tz)
    instant = now.astimezone(timezone.utc) + timedelta(minutes=minutes)
    if latest is not None:
        instant = min(instant, latest)
    local = instant.astimezone(tz)
    if local.fold:
        # SQLite discards fold; retain the exact instant in an unambiguous zone.
        return instant.replace(tzinfo=None), "UTC"
    return local.replace(tzinfo=None), tz_name


def calculate_assignment_deadline(
    booking_date: date,
    start_time: Optional[time] = None,
    *,
    now_salon: Optional[datetime] = None,
) -> Tuple[datetime, str]:
    now_m = now_salon or get_salon_now()
    if booking_date == now_m.date():
        timeout_mins = int(settings.salon.get("timeout_today_minutes", 10))
    else:
        timeout_mins = int(settings.salon.get("timeout_future_minutes", 30))
    latest = salon_local_to_utc(booking_date, start_time) if start_time is not None else None
    return store_elapsed_deadline(now_m, timeout_mins, latest=latest)


async def rebase_active_deadlines_for_timezone(
    session: AsyncSession,
    old_tz_name: str,
    new_tz_name: str,
) -> int:
    """Re-anchor open assignment and reassign deadlines after a studio timezone change."""
    async with serializable_write(session, exclusive=True):
        rows = list(
            (
                await session.execute(
                    select(Booking).where(
                        Booking.status.in_(("pending", "awaiting_client_choice")),
                        (
                            Booking.assignment_deadline.is_not(None)
                            | Booking.client_reassign_deadline.is_not(None)
                        ),
                        (
                            Booking.deadline_tz.is_(None)
                            | (Booking.deadline_tz != new_tz_name)
                        ),
                    )
                )
            ).scalars().all()
        )
        updated = 0
        for b in rows:
            src_tz = b.deadline_tz or old_tz_name
            destinations = [
                convert_salon_naive_datetime(value, src_tz, new_tz_name)
                for value in (b.assignment_deadline, b.client_reassign_deadline)
                if value is not None
            ]
            destination_tz = new_tz_name
            if any(
                salon_local_to_utc(value.date(), value.time(), new_tz_name)
                != salon_local_to_utc(value.date(), value.time(), new_tz_name, fold=1)
                for value in destinations
            ):
                # SQLite drops fold; UTC can represent both occurrences without ambiguity.
                destination_tz = "UTC"
            if src_tz != destination_tz or b.deadline_tz != destination_tz:
                if src_tz != destination_tz:
                    if b.assignment_deadline is not None:
                        b.assignment_deadline = convert_salon_naive_datetime(
                            b.assignment_deadline, src_tz, destination_tz
                        )
                    if b.client_reassign_deadline is not None:
                        b.client_reassign_deadline = convert_salon_naive_datetime(
                            b.client_reassign_deadline, src_tz, destination_tz
                        )
                b.deadline_tz = destination_tz
                updated += 1
        if updated:
            await session.commit()
        return updated
