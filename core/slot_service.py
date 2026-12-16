"""
Slot calculation and schedule availability service.
Pure domain logic: calculating free intervals, handling working hours,
service duration matching, and master load balancing.
"""
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import (
    get_salon_now,
    get_salon_timezone,
    is_valid_salon_local_datetime,
    salon_local_to_utc,
    settings,
)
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
        raise ValueError(OUTSIDE_HOURS_ERROR)
    for point in (start_time, end.time()):
        if not is_valid_salon_local_datetime(target_date, point):
            raise ValueError(DST_INTERVAL_ERROR)
        if salon_local_to_utc(target_date, point) != salon_local_to_utc(target_date, point, fold=1):
            raise ValueError(DST_INTERVAL_ERROR)
    if salon_local_to_utc(target_date, end.time()) - salon_local_to_utc(target_date, start_time) != duration:
        raise ValueError(DST_INTERVAL_ERROR)
    return end.time()


def booking_interval_end(target_date: date, start_time: time, minutes: int) -> Optional[time]:
    """Accept only intervals the same-day wall-clock storage can represent unambiguously."""
    try:
        return resolve_booking_interval_end(target_date, start_time, minutes)
    except ValueError:
        return None


def _resolve_slot_query_context(
    target_date: date,
    now_override: Optional[datetime],
) -> Optional[datetime]:
    step_minutes = int(settings.booking.get("slot_step_minutes", 30))
    if step_minutes <= 0:
        raise ValueError("Шаг слота (slot_step_minutes) должен быть больше 0")

    current_dt = now_override or get_salon_now()
    horizon_days = int(settings.booking.get("horizon_days", 14))
    if target_date < current_dt.date() or target_date > (current_dt.date() + timedelta(days=horizon_days)):
        return None
    return current_dt


def _calculate_master_slots(
    master: Master,
    service: Service,
    existing_bookings: Sequence[Booking],
    blocked_intervals: Sequence[BlockedInterval],
    target_date: date,
    current_dt: datetime,
    include_unavailable: bool = False,
    ignore_lead_time: bool = False,
    blocked_start_times: Optional[set[time]] = None,
) -> List[Dict[str, Any]]:
    """Compute available (and optionally unavailable) slots for a single master."""
    if not master.is_active or master.archived_at is not None:
        return []

    start_hour = int(settings.booking.get("work_start_hour", 10))
    end_hour = int(settings.booking.get("work_end_hour", 21))
    step_minutes = int(settings.booking.get("slot_step_minutes", 30))
    if step_minutes <= 0:
        raise ValueError("Шаг слота (slot_step_minutes) должен быть больше 0")
    duration_minutes = service.duration_minutes

    work_start = time(start_hour, 0)
    work_end = time(end_hour, 0)

    min_lead_minutes = 0 if ignore_lead_time else int(settings.booking.get("min_lead_minutes", 30))
    tz = get_salon_timezone(str(settings.salon.get("timezone") or "Europe/Moscow"))
    current_utc = (
        current_dt.astimezone(timezone.utc)
        if current_dt.tzinfo is not None
        else current_dt.replace(tzinfo=tz).astimezone(timezone.utc)
    )
    earliest_utc = current_utc + timedelta(minutes=min_lead_minutes)

    slots: List[Dict[str, Any]] = []
    cursor_dt = datetime.combine(target_date, work_start)
    work_end_dt = datetime.combine(target_date, work_end)

    while cursor_dt + timedelta(minutes=duration_minutes) <= work_end_dt:
        slot_start_time = cursor_dt.time()
        slot_end_time = booking_interval_end(target_date, slot_start_time, duration_minutes)
        if slot_end_time is None:
            cursor_dt += timedelta(minutes=step_minutes)
            continue

        # Check if in past or inside lead-time window using true UTC instant
        slot_start_utc = salon_local_to_utc(target_date, slot_start_time)
        if slot_start_utc < earliest_utc:
            cursor_dt += timedelta(minutes=step_minutes)
            continue

        # Check overlapping bookings: [slot_start, slot_end) vs [b_start, b_end)
        has_booking_conflict = False
        for b in existing_bookings:
            if slot_start_time < b.end_time and slot_end_time > b.start_time:
                has_booking_conflict = True
                break

        # Check overlapping blocked intervals
        has_block_conflict = False
        if not has_booking_conflict:
            for blk in blocked_intervals:
                if slot_start_time < blk.end_time and slot_end_time > blk.start_time:
                    has_block_conflict = True
                    break

        has_declined_conflict = bool(blocked_start_times and slot_start_time in blocked_start_times)

        if has_booking_conflict or has_block_conflict or has_declined_conflict:
            if include_unavailable:
                slots.append({
                    "start_time": slot_start_time.strftime("%H:%M"),
                    "end_time": slot_end_time.strftime("%H:%M"),
                    "duration_minutes": duration_minutes,
                    "available": False,
                    "reason": "break" if has_block_conflict else "booked",
                })
            cursor_dt += timedelta(minutes=step_minutes)
            continue

        slots.append({
            "start_time": slot_start_time.strftime("%H:%M"),
            "end_time": slot_end_time.strftime("%H:%M"),
            "duration_minutes": duration_minutes,
            "available": True,
            "reason": None,
        })

        cursor_dt += timedelta(minutes=step_minutes)

    return slots


async def _load_active_service(session: AsyncSession, service_id: int) -> Optional[Service]:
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
    exclude_booking_id: Optional[int],
) -> tuple[Dict[int, List[Booking]], Dict[int, List[BlockedInterval]]]:
    booking_conditions = [
        Booking.master_id.in_(master_ids),
        Booking.booking_date == target_date,
        Booking.status.in_(ACTIVE_BOOKING_STATUSES),
    ]
    if exclude_booking_id is not None:
        booking_conditions.append(Booking.id != exclude_booking_id)

    res_bookings = await session.execute(select(Booking).where(*booking_conditions))
    bookings_by_master: Dict[int, List[Booking]] = defaultdict(list)
    for b in res_bookings.scalars().all():
        bookings_by_master[b.master_id].append(b)

    res_blocks = await session.execute(
        select(BlockedInterval).where(
            BlockedInterval.master_id.in_(master_ids),
            BlockedInterval.booking_date == target_date,
        )
    )
    blocks_by_master: Dict[int, List[BlockedInterval]] = defaultdict(list)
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
    exclude_booking_id: Optional[int],
    declined_slot_start: Optional[time],
    declined_master_set: set[int],
) -> List[Dict[str, Any]]:
    active_masters = await get_masters_sorted_by_daily_load(session, target_date)
    if not active_masters:
        return []

    master_ids = [m.id for m in active_masters]
    bookings_by_master, blocks_by_master = await _load_master_schedule_data(
        session, master_ids, target_date, exclude_booking_id
    )

    slot_map: Dict[str, Dict[str, Any]] = {}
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
    exclude_booking_id: Optional[int],
    declined_slot_start: Optional[time],
    declined_master_set: set[int],
) -> List[Dict[str, Any]]:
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
    master_id: Optional[int],
    service_id: int,
    target_date: date,
    now_override: Optional[datetime] = None,
    include_unavailable: bool = False,
    ignore_lead_time: bool = False,
    exclude_booking_id: Optional[int] = None,
    exclude_master_ids_for_slot: Optional[tuple[date, time, Sequence[int]]] = None,
) -> List[Dict[str, Any]]:
    declined_slot_start: Optional[time] = None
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
