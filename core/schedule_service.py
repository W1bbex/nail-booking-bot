import hashlib
import sqlite3
from datetime import date, datetime, time
from typing import Any, List, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import selectinload

from core.catalog_service import get_all_masters
from core.config import get_salon_now, settings
from core.db_transactions import date_lock_key, serializable_write
from core.exceptions import BookingConflictError, EntityNotFoundError
from core.logger import setup_logger
from core.models import (
    ACTIVE_BOOKING_STATUSES,
    BlockedInterval,
    Booking,
    Master,
)
from core.sqlite_errors import matches_sqlite_constraint

logger = setup_logger("schedule_service")


async def get_masters_sorted_by_daily_load(
    session: AsyncSession,
    target_date: date,
    exclude_booking_id: Optional[int] = None,
) -> List[Master]:
    masters_res = await session.execute(
        select(Master)
        .where(Master.is_active.is_(True), Master.archived_at.is_(None))
        .order_by(Master.id)
    )
    active_masters = list(masters_res.scalars().all())
    if not active_masters:
        return []

    count_stmt = select(Booking.master_id, func.count(Booking.id)).where(
        Booking.booking_date == target_date,
        Booking.status.in_(ACTIVE_BOOKING_STATUSES),
    )
    if exclude_booking_id is not None:
        count_stmt = count_stmt.where(Booking.id != exclude_booking_id)

    counts_res = await session.execute(count_stmt.group_by(Booking.master_id))
    load_map = {row[0]: int(row[1]) for row in counts_res.fetchall()}
    active_masters.sort(key=lambda m: (load_map.get(m.id, 0), m.id))
    return active_masters


async def get_free_active_masters(
    session: AsyncSession,
    booking_date: date,
    start_time: time,
    end_time: time,
    exclude_ids: Optional[List[int]] = None,
    exclude_booking_id: Optional[int] = None,
) -> List[Master]:
    exclude_set = set(exclude_ids or [])
    all_sorted = await get_masters_sorted_by_daily_load(
        session, booking_date, exclude_booking_id=exclude_booking_id
    )
    free_masters = []

    for m in all_sorted:
        if m.id in exclude_set or not m.is_active or m.archived_at is not None:
            continue

        conflict_stmt = select(Booking).where(
            Booking.master_id == m.id,
            Booking.booking_date == booking_date,
            Booking.status.in_(ACTIVE_BOOKING_STATUSES),
            Booking.start_time < end_time,
            Booking.end_time > start_time,
        )
        if exclude_booking_id is not None:
            conflict_stmt = conflict_stmt.where(Booking.id != exclude_booking_id)

        conflict = (await session.execute(conflict_stmt)).scalars().first()
        if conflict:
            continue

        blocked = (await session.execute(
            select(BlockedInterval).where(
                BlockedInterval.master_id == m.id,
                BlockedInterval.booking_date == booking_date,
                BlockedInterval.start_time < end_time,
                BlockedInterval.end_time > start_time,
            )
        )).scalars().first()
        if blocked:
            continue

        free_masters.append(m)

    return free_masters


async def get_day_schedule(
    session: AsyncSession,
    target_date: date,
) -> Tuple[List[Booking], List[BlockedInterval]]:
    """Fetch all bookings and blocked intervals for a single salon date."""
    res_bookings = await session.execute(
        select(Booking)
        .options(
            selectinload(Booking.master),
            selectinload(Booking.service),
            selectinload(Booking.client_user),
        )
        .where(Booking.booking_date == target_date)
        .order_by(Booking.start_time)
    )
    bookings = list(res_bookings.scalars().all())

    res_blocks = await session.execute(
        select(BlockedInterval)
        .options(selectinload(BlockedInterval.master))
        .where(BlockedInterval.booking_date == target_date)
        .order_by(BlockedInterval.start_time)
    )
    blocks = list(res_blocks.scalars().all())
    return bookings, blocks


async def block_time_interval(
    session: AsyncSession,
    master_id: int,
    block_date: date,
    start_time: time,
    end_time: time,
    reason: Optional[str] = "Технический перерыв",
    admin_telegram_id: Optional[int] = None,
    now_override: Optional[datetime] = None,
) -> BlockedInterval:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise PermissionError("Блокировка времени доступна только администраторам")

    if start_time >= end_time:
        raise ValueError("Время начала блокировки должно быть раньше времени окончания")

    now_dt = now_override or get_salon_now()
    if block_date < now_dt.date():
        raise ValueError("Нельзя установить перерыв на прошедшую дату")
    if block_date == now_dt.date() and end_time <= now_dt.time():
        raise ValueError("Нельзя установить перерыв в прошедшем времени")

    async with serializable_write(session, keys=(date_lock_key(block_date),)):
        master = (await session.execute(
            select(Master).where(Master.id == master_id, Master.archived_at.is_(None))
        )).scalar_one_or_none()
        if not master:
            raise EntityNotFoundError(f"Мастер #{master_id} не найден или деактивирован")

        existing_block = (await session.execute(
            select(BlockedInterval).where(
                BlockedInterval.master_id == master_id,
                BlockedInterval.booking_date == block_date,
                BlockedInterval.start_time < end_time,
                BlockedInterval.end_time > start_time,
            )
        )).scalars().first()

        if existing_block:
            raise ValueError(
                f"У мастера уже установлен перерыв на это время "
                f"({existing_block.start_time.strftime('%H:%M')} — {existing_block.end_time.strftime('%H:%M')})"
            )

        conflict = (await session.execute(
            select(Booking).where(
                Booking.master_id == master_id,
                Booking.booking_date == block_date,
                Booking.status.in_(ACTIVE_BOOKING_STATUSES),
                Booking.start_time < end_time,
                Booking.end_time > start_time,
            )
        )).scalars().first()

        if conflict:
            raise ValueError(
                f"Невозможно заблокировать интервал: на это время уже есть активная запись #{conflict.id} "
                f"({conflict.client_name})"
            )

        interval = BlockedInterval(
            master_id=master_id,
            booking_date=block_date,
            start_time=start_time,
            end_time=end_time,
            reason=reason,
        )
        session.add(interval)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            if matches_sqlite_constraint(
                exc, sqlite3.SQLITE_CONSTRAINT_TRIGGER, "BLOCKED_INTERVAL_BOOKING_OVERLAP"
            ):
                raise BookingConflictError(
                    "Невозможно заблокировать интервал: на это время уже есть активная запись"
                ) from exc
            raise
        await session.refresh(interval)
        logger.info(f"Blocked interval created for master {master_id} on {block_date}: {start_time}-{end_time}")
        return interval


async def block_all_masters_time_interval(
    session: AsyncSession,
    block_date: date,
    start_time: time,
    end_time: time,
    reason: Optional[str] = "Технический перерыв",
    admin_telegram_id: Optional[int] = None,
    now_override: Optional[datetime] = None,
) -> List[BlockedInterval]:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise PermissionError("Блокировка времени доступна только администраторам")

    if start_time >= end_time:
        raise ValueError("Время начала блокировки должно быть раньше времени окончания")

    now_dt = now_override or get_salon_now()
    if block_date < now_dt.date():
        raise ValueError("Нельзя установить перерыв на прошедшую дату")
    if block_date == now_dt.date() and end_time <= now_dt.time():
        raise ValueError("Нельзя установить перерыв в прошедшем времени")

    async with serializable_write(session, keys=(date_lock_key(block_date),)):
        masters = await get_all_masters(session, include_inactive=False)
        if not masters:
            raise ValueError("Нет активных мастеров для блокировки времени")

        # Validate all masters first to guarantee transactional atomicity
        for m in masters:
            existing_block = (await session.execute(
                select(BlockedInterval).where(
                    BlockedInterval.master_id == m.id,
                    BlockedInterval.booking_date == block_date,
                    BlockedInterval.start_time < end_time,
                    BlockedInterval.end_time > start_time,
                )
            )).scalars().first()
            if existing_block:
                raise ValueError(
                    f"У мастера {m.full_name} уже установлен перерыв на это время "
                    f"({existing_block.start_time.strftime('%H:%M')} — {existing_block.end_time.strftime('%H:%M')})"
                )

            conflict = (await session.execute(
                select(Booking).where(
                    Booking.master_id == m.id,
                    Booking.booking_date == block_date,
                    Booking.status.in_(ACTIVE_BOOKING_STATUSES),
                    Booking.start_time < end_time,
                    Booking.end_time > start_time,
                )
            )).scalars().first()
            if conflict:
                raise ValueError(
                    f"Невозможно заблокировать интервал: у мастера {m.full_name} уже есть активная запись #{conflict.id} "
                    f"({conflict.client_name})"
                )

        created_intervals = []
        for m in masters:
            interval = BlockedInterval(
                master_id=m.id,
                booking_date=block_date,
                start_time=start_time,
                end_time=end_time,
                reason=reason,
            )
            session.add(interval)
            created_intervals.append(interval)

        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            if matches_sqlite_constraint(
                exc, sqlite3.SQLITE_CONSTRAINT_TRIGGER, "BLOCKED_INTERVAL_BOOKING_OVERLAP"
            ):
                raise BookingConflictError(
                    "Невозможно заблокировать интервал: на это время уже есть активная запись"
                ) from exc
            raise
        for interval in created_intervals:
            await session.refresh(interval)
        logger.info(
            f"Blocked intervals batch created for {len(created_intervals)} masters on {block_date}: {start_time}-{end_time}"
        )
        return created_intervals


def build_block_fingerprint(interval: Any) -> str:
    """Return a compact 12-hex-char fingerprint tying an unblock action to a specific break instance."""
    token_part = getattr(interval, "mutation_token", None) or getattr(interval, "reason", None) or ""
    raw = (
        f"{getattr(interval, 'master_id', 0)}|"
        f"{interval.booking_date.isoformat()}|"
        f"{interval.start_time.strftime('%H:%M')}|"
        f"{interval.end_time.strftime('%H:%M')}|"
        f"{token_part}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


async def get_blocked_interval_by_id(
    session: AsyncSession,
    interval_id: int,
) -> Optional[BlockedInterval]:
    res = await session.execute(
        select(BlockedInterval)
        .options(selectinload(BlockedInterval.master))
        .where(BlockedInterval.id == interval_id)
    )
    return res.scalar_one_or_none()


async def unblock_time_interval(
    session: AsyncSession,
    interval_id: int,
    admin_telegram_id: Optional[int] = None,
    *,
    expected_date: Optional[date] = None,
    expected_token: Optional[str] = None,
) -> BlockedInterval:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise PermissionError("Разблокировка времени доступна только администраторам")

    peek_date = expected_date
    if peek_date is None:
        stmt = select(BlockedInterval.booking_date).where(BlockedInterval.id == interval_id)
        bind = session.bind
        if not session.in_transaction() and isinstance(bind, AsyncEngine):
            async with bind.connect() as peek_conn:
                peek_date = (await peek_conn.execute(stmt)).scalar_one_or_none()
        else:
            peek_date = (await session.execute(stmt)).scalar_one_or_none()
    lock_keys = [date_lock_key(peek_date)] if peek_date is not None else [f"block:{interval_id}"]

    async with serializable_write(session, keys=lock_keys):
        res = await session.execute(
            select(BlockedInterval)
            .options(selectinload(BlockedInterval.master))
            .execution_options(populate_existing=True)
            .where(BlockedInterval.id == interval_id)
        )
        interval = res.scalar_one_or_none()
        if not interval:
            raise EntityNotFoundError(f"Заблокированный интервал #{interval_id} не найден")
        if expected_date is not None and interval.booking_date != expected_date:
            raise BookingConflictError(
                f"Блокировка #{interval_id} относится к дате {interval.booking_date.isoformat()}, "
                f"а не к {expected_date.isoformat()}"
            )
        if expected_token is not None and build_block_fingerprint(interval) != expected_token:
            raise BookingConflictError(
                f"Блокировка #{interval_id} была изменена или заменена другим администратором"
            )

        await session.delete(interval)
        await session.commit()
        logger.info(f"Unblocked interval #{interval_id} for master {interval.master_id} on {interval.booking_date}")
        return interval


async def get_blocked_intervals(
    session: AsyncSession,
    target_date: Optional[date] = None,
    master_id: Optional[int] = None,
    min_date: Optional[date] = None,
) -> List[BlockedInterval]:
    stmt = (
        select(BlockedInterval)
        .options(selectinload(BlockedInterval.master))
        .order_by(BlockedInterval.booking_date, BlockedInterval.start_time)
    )
    if target_date:
        stmt = stmt.where(BlockedInterval.booking_date == target_date)
    if min_date:
        stmt = stmt.where(BlockedInterval.booking_date >= min_date)
    if master_id:
        stmt = stmt.where(BlockedInterval.master_id == master_id)
    res = await session.execute(stmt)
    return list(res.scalars().all())
