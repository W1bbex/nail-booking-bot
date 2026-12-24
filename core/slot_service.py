"""
Slot calculation and schedule availability service.
Pure domain logic: calculating free intervals, handling working hours,
service duration matching, and master load balancing.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import (
    get_salon_now,
    get_salon_timezone,
    is_valid_salon_local_datetime,
    salon_local_to_utc,
    settings,
)
from core.exceptions import DomainError
from core.logger import setup_logger
from core.models import (
    ACTIVE_BOOKING_STATUSES,
    BlockedInterval,
    Booking,
    Master,
    Service,
)
from core.schedule_service import get_masters_sorted_by_daily_load

logger = setup_logger("slot_service")
DST_INTERVAL_ERROR = "Выбранное время недоступно в часовом поясе студии из-за перевода часов"
OUTSIDE_HOURS_ERROR = "Выбранное время выходит за рамки рабочего графика студии"


def resolve_booking_interval_end(target_date: date, start_time: time, minutes: int) -> time:
    """Resolve same-day wall-clock end time, rejecting midnight overflow and DST anomalies."""
    duration = timedelta(minutes=minutes)
    end = datetime.combine(target_date, start_time) + duration
    if minutes <= 0 or end.date() != target_date:
        raise DomainError(OUTSIDE_HOURS_ERROR)
    for point in (start_time, end.time()):
        if not is_valid_salon_local_datetime(target_date, point):
            raise DomainError(DST_INTERVAL_ERROR)
        if salon_local_to_utc(target_date, point) != salon_local_to_utc(target_date, point, fold=1):
            raise DomainError(DST_INTERVAL_ERROR)
    if salon_local_to_utc(target_date, end.time()) - salon_local_to_utc(target_date, start_time) != duration:
        raise DomainError(DST_INTERVAL_ERROR)
    return end.time()


def booking_interval_end(target_date: date, start_time: time, minutes: int) -> time | None:
    """Accept only intervals the same-day wall-clock storage can represent unambiguously."""
    try:
        return resolve_booking_interval_end(target_date, start_time, minutes)
    except ValueError:
        return None


def _resolve_slot_query_context(
    target_date: date,
    now_override: datetime | None,
) -> datetime | None:
    step_minutes = int(settings.booking.get("slot_step_minutes", 30))
    if step_minutes <= 0:
        raise DomainError("Шаг слота (slot_step_minutes) должен быть больше 0")

    current_dt = now_override or get_salon_now()
    horizon_days = int(settings.booking.get("horizon_days", 14))
    if target_date < current_dt.date() or target_date > (current_dt.date() + timedelta(days=horizon_days)):
        return None
    return current_dt


def _compute_earliest_slot_utc(current_dt: datetime, *, ignore_lead_time: bool) -> datetime:
    min_lead_minutes = 0 if ignore_lead_time else int(settings.booking.get("min_lead_minutes", 30))
    tz = get_salon_timezone(str(settings.salon.get("timezone") or "Europe/Moscow"))
    current_utc = (
        current_dt.astimezone(UTC)
        if current_dt.tzinfo is not None
        else current_dt.replace(tzinfo=tz).astimezone(UTC)
    )
    return current_utc + timedelta(minutes=min_lead_minutes)


def _classify_slot_conflict(
    slot_start: time,
    slot_end: time,
    existing_bookings: Sequence[Booking],
    blocked_intervals: Sequence[BlockedInterval],
    blocked_start_times: set[time] | None,
) -> str | None:
    """Return 'booked', 'break', or None for a candidate slot interval."""
    if any(slot_start < b.end_time and slot_end > b.start_time for b in existing_bookings):
        return "booked"
    if any(slot_start < blk.end_time and slot_end > blk.start_time for blk in blocked_intervals):
        return "break"
    if blocked_start_times and slot_start in blocked_start_times:
        return "booked"
    return None


def _calculate_master_slots(
    master: Master,
    service: Service,
    existing_bookings: Sequence[Booking],
    blocked_intervals: Sequence[BlockedInterval],
    target_date: date,
    current_dt: datetime,
    include_unavailable: bool = False,
    ignore_lead_time: bool = False,
    blocked_start_times: set[time] | None = None,
) -> list[dict[str, Any]]:
    """Compute available (and optionally unavailable) slots for a single master."""
    if not master.is_active or master.archived_at is not None:
        return []

    start_hour = int(settings.booking.get("work_start_hour", 10))
    end_hour = int(settings.booking.get("work_end_hour", 21))
    step_minutes = int(settings.booking.get("slot_step_minutes", 30))
    if step_minutes <= 0:
        raise DomainError("Шаг слота (slot_step_minutes) должен быть больше 0")

    duration_minutes = service.duration_minutes
    earliest_utc = _compute_earliest_slot_utc(current_dt, ignore_lead_time=ignore_lead_time)
    slots: list[dict[str, Any]] = []
    cursor_dt = datetime.combine(target_date, time(start_hour, 0))
    work_end_dt = datetime.combine(target_date, time(end_hour, 0))
    step_delta = timedelta(minutes=step_minutes)
    duration_delta = timedelta(minutes=duration_minutes)

    while cursor_dt + duration_delta <= work_end_dt:
        slot_start_time = cursor_dt.time()
        cursor_dt += step_delta

        slot_end_time = booking_interval_end(target_date, slot_start_time, duration_minutes)
        if slot_end_time is None or salon_local_to_utc(target_date, slot_start_time) < earliest_utc:
            continue

        conflict_reason = _classify_slot_conflict(
            slot_start_time, slot_end_time, existing_bookings, blocked_intervals, blocked_start_times
        )
        if conflict_reason is not None and not include_unavailable:
            continue

        slots.append(
            {
                "start_time": slot_start_time.strftime("%H:%M"),
                "end_time": slot_end_time.strftime("%H:%M"),
                "duration_minutes": duration_minutes,
                "available": conflict_reason is None,
                "reason": conflict_reason,
            }
        )

    return slots


async def _load_active_service(session: AsyncSession, service_id: int) -> Service | None:
    return (
        await session.execute(
            select(Service).where(
                Service.id == service_id,
                Service.is_active.is_(True),
                Service.archived_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def _load_master_schedule_data(
    session: AsyncSession,
    master_ids: Sequence[int],
    target_date: date,
    exclude_booking_id: int | None,
) -> tuple[dict[int, list[Booking]], dict[int, list[BlockedInterval]]]:
    booking_conditions = [
        Booking.master_id.in_(master_ids),
        Booking.booking_date == target_date,
        Booking.status.in_(ACTIVE_BOOKING_STATUSES),
    ]
    if exclude_booking_id is not None:
        booking_conditions.append(Booking.id != exclude_booking_id)

    res_bookings = await session.execute(select(Booking).where(*booking_conditions))
    bookings_by_master: dict[int, list[Booking]] = defaultdict(list)
    for b in res_bookings.scalars().all():
        bookings_by_master[b.master_id].append(b)

    res_blocks = await session.execute(
        select(BlockedInterval).where(
            BlockedInterval.master_id.in_(master_ids),
            BlockedInterval.booking_date == target_date,
        )
    )
    blocks_by_master: dict[int, list[BlockedInterval]] = defaultdict(list)
    for blk in res_blocks.scalars().all():
        blocks_by_master[blk.master_id].append(blk)
    return bookings_by_master, blocks_by_master


async def _get_any_master_slots(
    session: AsyncSession,
    service: Service,
    target_date: date,
    current_dt: datetime,
    *,
    include_unavailable: bool,
    ignore_lead_time: bool,
    exclude_booking_id: int | None,
    declined_slot_start: time | None,
    declined_master_set: set[int],
) -> list[dict[str, Any]]:
    active_masters = await get_masters_sorted_by_daily_load(session, target_date)
    if not active_masters:
        return []

    master_ids = [m.id for m in active_masters]
    bookings_by_master, blocks_by_master = await _load_master_schedule_data(
        session, master_ids, target_date, exclude_booking_id
    )

    slot_map: dict[str, dict[str, Any]] = {}
    for m in active_masters:
        blocked_starts = (
            {declined_slot_start}
            if declined_slot_start is not None and m.id in declined_master_set
            else None
        )
        m_slots = _calculate_master_slots(
            master=m,
            service=service,
            existing_bookings=bookings_by_master.get(m.id, []),
            blocked_intervals=blocks_by_master.get(m.id, []),
            target_date=target_date,
            current_dt=current_dt,
            include_unavailable=include_unavailable,
            ignore_lead_time=ignore_lead_time,
            blocked_start_times=blocked_starts,
        )
        for s in m_slots:
            st = s["start_time"]
            is_avail = s.get("available", True)
            if st not in slot_map or (is_avail and not slot_map[st].get("available", True)):
                slot_copy = dict(s)
                slot_copy["master_id"] = m.id if is_avail else 0
                slot_copy["master_name"] = m.full_name if is_avail else ""
                slot_map[st] = slot_copy

    return [slot_map[k] for k in sorted(slot_map.keys())]


async def _get_single_master_slots(
    session: AsyncSession,
    master_id: int,
    service: Service,
    target_date: date,
    current_dt: datetime,
    *,
    include_unavailable: bool,
    ignore_lead_time: bool,
    exclude_booking_id: int | None,
    declined_slot_start: time | None,
    declined_master_set: set[int],
) -> list[dict[str, Any]]:
    master = (
        await session.execute(
            select(Master).where(
                Master.id == master_id,
                Master.is_active.is_(True),
                Master.archived_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if not master:
        return []

    bookings_by_master, blocks_by_master = await _load_master_schedule_data(
        session, [master_id], target_date, exclude_booking_id
    )
    blocked_starts = (
        {declined_slot_start}
        if declined_slot_start is not None and master.id in declined_master_set
        else None
    )
    return _calculate_master_slots(
        master=master,
        service=service,
        existing_bookings=bookings_by_master.get(master_id, []),
        blocked_intervals=blocks_by_master.get(master_id, []),
        target_date=target_date,
        current_dt=current_dt,
        include_unavailable=include_unavailable,
        ignore_lead_time=ignore_lead_time,
        blocked_start_times=blocked_starts,
    )


async def get_available_slots(
    session: AsyncSession,
    master_id: int | None,
    service_id: int,
    target_date: date,
    now_override: datetime | None = None,
    include_unavailable: bool = False,
    ignore_lead_time: bool = False,
    exclude_booking_id: int | None = None,
    exclude_master_ids_for_slot: tuple[date, time, Sequence[int]] | None = None,
) -> list[dict[str, Any]]:
    declined_slot_start: time | None = None
    declined_master_set: set[int] = set()
    if exclude_master_ids_for_slot is not None:
        slot_date, slot_start, excluded_ids = exclude_master_ids_for_slot
        if target_date == slot_date:
            declined_slot_start = slot_start
            declined_master_set = set(excluded_ids)

    service = await _load_active_service(session, service_id)
    if service is None:
        return []

    current_dt = _resolve_slot_query_context(target_date, now_override)
    if current_dt is None:
        return []

    if not master_id:
        return await _get_any_master_slots(
            session,
            service,
            target_date,
            current_dt,
            include_unavailable=include_unavailable,
            ignore_lead_time=ignore_lead_time,
            exclude_booking_id=exclude_booking_id,
            declined_slot_start=declined_slot_start,
            declined_master_set=declined_master_set,
        )

    return await _get_single_master_slots(
        session,
        master_id,
        service,
        target_date,
        current_dt,
        include_unavailable=include_unavailable,
        ignore_lead_time=ignore_lead_time,
        exclude_booking_id=exclude_booking_id,
        declined_slot_start=declined_slot_start,
        declined_master_set=declined_master_set,
    )
