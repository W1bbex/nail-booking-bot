"""Read-only booking queries and manual-client virtual Telegram ID resolution."""

from __future__ import annotations

from datetime import date

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement

from core.db_transactions import close_readonly_sqlite_transaction
from core.exceptions import DomainError
from core.models import Booking, User
from core.security import canonical_phone_digits, deterministic_virtual_telegram_id, normalize_phone


async def _allocate_virtual_telegram_id(
    session: AsyncSession,
    seed_phone: str,
    target_digits: str,
) -> int:
    for attempt in range(1000):
        salt = "" if attempt == 0 else str(attempt)
        candidate_id = deterministic_virtual_telegram_id(seed_phone, salt=salt)
        holder = (
            await session.execute(select(User).where(User.telegram_id == candidate_id))
        ).scalar_one_or_none()
        if holder is None:
            return candidate_id
        if target_digits and canonical_phone_digits(holder.phone or "") == target_digits:
            return holder.telegram_id
    raise DomainError("Не удалось выделить уникальный виртуальный ID клиента")


async def resolve_manual_client_telegram_id(session: AsyncSession, phone: str) -> int:
    """Find an existing client by normalized phone or allocate a collision-free virtual ID."""
    clean_phone = (phone or "").strip()
    norm_phone = normalize_phone(clean_phone)
    target_digits = canonical_phone_digits(clean_phone)

    phone_candidates = {p for p in (norm_phone, clean_phone) if p}
    if len(target_digits) == 11 and target_digits.startswith("7"):
        phone_candidates.add("8" + target_digits[1:])
        phone_candidates.add(target_digits)

    try:
        if phone_candidates:
            matching_clients = (
                await session.execute(
                    select(User)
                    .where(User.telegram_id < 0, User.phone.in_(phone_candidates))
                    .order_by(User.id.asc())
                )
            ).scalars().all()
            for existing_client in matching_clients:
                if not target_digits or canonical_phone_digits(existing_client.phone or "") == target_digits:
                    return existing_client.telegram_id

        if target_digits:
            stripped_phone: ColumnElement[str] = func.replace(User.phone, " ", "")
            for ch in ("-", "(", ")", "+", "\u00a0"):
                stripped_phone = func.replace(stripped_phone, ch, "")
            suffix = target_digits[-10:] if len(target_digits) >= 10 else target_digits
            pattern = f"%{suffix}" if len(target_digits) >= 10 else suffix
            users_with_phone = (
                await session.execute(
                    select(User)
                    .where(
                        User.telegram_id < 0,
                        User.phone.is_not(None),
                        stripped_phone.like(pattern),
                    )
                    .order_by(User.id.asc())
                )
            ).scalars().all()
            for existing_user in users_with_phone:
                if canonical_phone_digits(existing_user.phone or "") == target_digits:
                    return existing_user.telegram_id

        return await _allocate_virtual_telegram_id(session, norm_phone or clean_phone, target_digits)
    finally:
        await close_readonly_sqlite_transaction(session)


async def list_bookings(
    session: AsyncSession,
    *,
    status_filter: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[Booking]:
    stmt = (
        select(Booking)
        .options(
            selectinload(Booking.master),
            selectinload(Booking.service),
            selectinload(Booking.client_user),
        )
        .order_by(desc(Booking.booking_date), desc(Booking.start_time))
    )
    if status_filter:
        stmt = stmt.where(Booking.status == status_filter)
    res = await session.execute(stmt.limit(limit).offset(offset))
    return list(res.scalars().all())


async def list_bookings_for_date(session: AsyncSession, target_date: date) -> list[Booking]:
    res = await session.execute(
        select(Booking)
        .options(selectinload(Booking.master), selectinload(Booking.service))
        .where(Booking.booking_date == target_date)
        .order_by(Booking.start_time)
    )
    return list(res.scalars().all())


async def list_client_bookings(session: AsyncSession, client_user_id: int) -> list[Booking]:
    res = await session.execute(
        select(Booking)
        .options(selectinload(Booking.service), selectinload(Booking.master))
        .where(Booking.client_user_id == client_user_id)
        .order_by(desc(Booking.booking_date), desc(Booking.start_time))
    )
    return list(res.scalars().all())


async def list_client_bookings_by_telegram_id(session: AsyncSession, telegram_id: int) -> list[Booking]:
    user = (
        await session.execute(select(User).where(User.telegram_id == telegram_id))
    ).scalar_one_or_none()
    if user is None:
        return []
    return await list_client_bookings(session, user.id)
