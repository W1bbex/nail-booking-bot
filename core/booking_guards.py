"""Shared validation guards, master/slot conflict checks, outbox, and idempotency helpers."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.booking_deadlines import calculate_assignment_deadline, format_utc_iso
from core.config import (
    get_salon_now,
    is_valid_salon_local_datetime,
    salon_local_to_utc,
    settings,
)
from core.exceptions import BookingConflictError, EntityNotFoundError
from core.models import (
    ACTIVE_BOOKING_STATUSES,
    BlockedInterval,
    Booking,
    IdempotencyRecord,
    Master,
    NotificationOutbox,
    Service,
    User,
    to_money,
)
from core.schedule_service import get_masters_sorted_by_daily_load
from core.security import canonical_phone_digits, normalize_phone
from core.slot_service import DST_INTERVAL_ERROR, OUTSIDE_HOURS_ERROR, get_available_slots
from core.sqlite_errors import (
    is_active_slot_integrity_error as is_active_slot_integrity_error,
)
from core.sqlite_errors import (
    is_client_overlap_integrity_error as is_client_overlap_integrity_error,
)


def mask_phone(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) >= 6:
        return f"+{digits[:2]}***{digits[-2:]}"
    return "***"


def add_outbox_event(
    session: AsyncSession,
    event_type: str,
    booking_id: int,
    payload: dict[str, Any] | None = None,
) -> NotificationOutbox:
    entry = NotificationOutbox(
        event_type=event_type,
        booking_id=booking_id,
        payload_json=json.dumps(payload or {}, ensure_ascii=False),
        status="pending",
    )
    session.add(entry)
    return entry


async def get_booking_with_relations(
    session: AsyncSession,
    booking_id: int,
    *,
    refresh: bool = False,
) -> Booking | None:
    stmt = (
        select(Booking)
        .options(
            selectinload(Booking.client_user),
            selectinload(Booking.master),
            selectinload(Booking.service),
        )
        .where(Booking.id == booking_id)
    )
    if refresh:
        stmt = stmt.execution_options(populate_existing=True)
    res = await session.execute(stmt)
    return res.scalar_one_or_none()


async def load_active_service(session: AsyncSession, service_id: int) -> Service:
    """Load an active non-archived service or raise EntityNotFoundError."""
    service = (
        await session.execute(
            select(Service).where(
                Service.id == service_id,
                Service.is_active.is_(True),
                Service.archived_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if service is None:
        raise EntityNotFoundError("Услуга не найдена или не активна")
    return service


def normalize_client_contact(
    client_name: str,
    client_phone: str,
    comment: str | None,
) -> tuple[str, str, str | None]:
    """Normalize client display name, phone number, and optional booking comment."""
    clean_name = client_name.strip() or "Гость"
    raw_phone = client_phone.strip()
    clean_phone = normalize_phone(raw_phone) or raw_phone
    clean_comment = comment.strip() if isinstance(comment, str) else None
    return clean_name, clean_phone, clean_comment or None


async def find_idempotent_replay(
    session: AsyncSession,
    client_telegram_id: int,
    idempotency_key: str | None,
    idempotency_hash: str | None,
) -> tuple[IdempotencyRecord | None, Booking | None]:
    if not idempotency_key:
        return None, None
    existing_idem = (
        await session.execute(
            select(IdempotencyRecord).where(
                IdempotencyRecord.scope == "create_booking",
                IdempotencyRecord.actor_telegram_id == client_telegram_id,
                IdempotencyRecord.idempotency_key == idempotency_key,
            )
        )
    ).scalar_one_or_none()
    if existing_idem is None:
        return None, None
    if existing_idem.request_hash != (idempotency_hash or ""):
        raise BookingConflictError(
            "Ключ идемпотентности уже использован с другими параметрами записи"
        )
    if existing_idem.booking_id is not None:
        existing_booking = await get_booking_with_relations(session, existing_idem.booking_id)
        if existing_booking is not None:
            return existing_idem, existing_booking
    return existing_idem, None


def validate_booking_time_window(
    booking_date: date,
    start_time: time,
    end_time: time,
    *,
    ignore_lead_time: bool,
    now_salon: datetime | None = None,
) -> None:
    start_hour = int(settings.booking.get("work_start_hour", 10))
    end_hour = int(settings.booking.get("work_end_hour", 21))
    work_end = time(end_hour, 0)
    if (
        start_time < time(start_hour, 0)
        or start_time >= work_end
        or end_time <= start_time
        or end_time > work_end
    ):
        raise ValueError(OUTSIDE_HOURS_ERROR)

    slot_step = int(settings.booking.get("slot_step_minutes", 30))
    if slot_step <= 0:
        raise ValueError("Шаг слота (slot_step_minutes) должен быть больше 0")
    offset_minutes = (start_time.hour - start_hour) * 60 + start_time.minute
    if offset_minutes < 0 or offset_minutes % slot_step != 0 or start_time.second != 0 or start_time.microsecond != 0:
        raise ValueError(f"Время записи должно быть кратно шагу слота ({slot_step} мин)")

    now_moscow = now_salon or get_salon_now()
    if not is_valid_salon_local_datetime(booking_date, start_time) or not is_valid_salon_local_datetime(
        booking_date, end_time
    ):
        raise ValueError(DST_INTERVAL_ERROR)

    slot_dt = datetime.combine(booking_date, start_time)
    if booking_date < now_moscow.date() or (booking_date == now_moscow.date() and slot_dt < now_moscow):
        raise ValueError("Нельзя записаться на прошедшее время")

    if not ignore_lead_time:
        min_lead_minutes = int(settings.booking.get("min_lead_minutes", 30))
        slot_utc = salon_local_to_utc(booking_date, start_time)
        now_utc = salon_local_to_utc(now_moscow.date(), now_moscow.time(), fold=now_moscow.fold)
        if slot_utc < now_utc + timedelta(minutes=min_lead_minutes):
            raise ValueError(
                f"Запись возможна минимум за {min_lead_minutes} минут до визита"
            )

    horizon_days = int(settings.booking.get("horizon_days", 14))
    max_booking_date = now_moscow.date() + timedelta(days=horizon_days)
    if booking_date > max_booking_date:
        raise ValueError(
            f"Запись доступна максимум на {horizon_days} дней вперед (до {max_booking_date.strftime('%d.%m.%Y')})"
        )


async def ensure_client_has_no_overlap(
    session: AsyncSession,
    client_telegram_id: int,
    booking_date: date,
    start_time: time,
    end_time: time,
    *,
    exclude_booking_id: int | None = None,
) -> User | None:
    user = (
        await session.execute(select(User).where(User.telegram_id == client_telegram_id))
    ).scalar_one_or_none()
    if user is None:
        return None
    conditions = [
        Booking.client_user_id == user.id,
        Booking.booking_date == booking_date,
        Booking.status.in_(ACTIVE_BOOKING_STATUSES),
        Booking.start_time < end_time,
        Booking.end_time > start_time,
    ]
    if exclude_booking_id is not None:
        conditions.append(Booking.id != exclude_booking_id)
    client_overlap = (
        await session.execute(select(Booking).where(*conditions))
    ).scalars().first()
    if client_overlap is not None:
        raise BookingConflictError(
            f"У вас уже есть активная запись на {start_time.strftime('%H:%M')} — "
            f"{end_time.strftime('%H:%M')}"
        )
    return user


def ensure_service_offer_matches(
    service: Service,
    expected_price: float | None = None,
    expected_duration_minutes: int | None = None,
) -> None:
    """Reject stale booking submissions when price or duration changed after client confirmation."""
    if expected_price is not None and to_money(expected_price) != to_money(service.price):
        raise BookingConflictError(
            "Стоимость услуги изменилась. Обновите страницу и подтвердите актуальную цену."
        )
    if expected_duration_minutes is not None and int(expected_duration_minutes) != int(service.duration_minutes):
        raise BookingConflictError(
            "Длительность услуги изменилась. Обновите страницу и выберите время заново."
        )


async def resolve_booking_master(
    session: AsyncSession,
    master_id: int,
    service_id: int,
    booking_date: date,
    start_time: time,
    *,
    ignore_lead_time: bool,
    exclude_master_ids: Sequence[int] | None = None,
    exclude_booking_id: int | None = None,
    now_salon: datetime | None = None,
) -> tuple[Master, bool]:
    is_any_master = not master_id
    excluded_set = set(exclude_master_ids or ())
    if not master_id:
        all_masters = await get_masters_sorted_by_daily_load(session, booking_date)
        st_str = start_time.strftime("%H:%M")
        now_override = now_salon or get_salon_now()
        for cand in all_masters:
            if cand.id in excluded_set:
                continue
            cand_slots = await get_available_slots(
                session=session,
                master_id=cand.id,
                service_id=service_id,
                target_date=booking_date,
                now_override=now_override,
                ignore_lead_time=ignore_lead_time,
                exclude_booking_id=exclude_booking_id,
            )
            if any(s["start_time"] == st_str for s in cand_slots):
                return cand, True
        raise BookingConflictError("На выбранное время нет свободных мастеров")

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
        raise EntityNotFoundError("Мастер не найден или недоступен для записи")
    return master, is_any_master


async def ensure_master_interval_free(
    session: AsyncSession,
    master: Master,
    booking_date: date,
    start_time: time,
    end_time: time,
    *,
    exclude_booking_id: int | None = None,
) -> None:
    conditions = [
        Booking.master_id == master.id,
        Booking.booking_date == booking_date,
        Booking.status.in_(ACTIVE_BOOKING_STATUSES),
        Booking.start_time < end_time,
        Booking.end_time > start_time,
    ]
    if exclude_booking_id is not None:
        conditions.append(Booking.id != exclude_booking_id)
    existing_conflict = (
        await session.execute(select(Booking).where(*conditions))
    ).scalars().first()
    if existing_conflict is not None:
        raise BookingConflictError(
            f"Выбранное время ({start_time.strftime('%H:%M')} — {end_time.strftime('%H:%M')}) "
            f"уже занято другим клиентом у мастера {master.full_name}"
        )

    existing_block = (
        await session.execute(
            select(BlockedInterval).where(
                BlockedInterval.master_id == master.id,
                BlockedInterval.booking_date == booking_date,
                BlockedInterval.start_time < end_time,
                BlockedInterval.end_time > start_time,
            )
        )
    ).scalars().first()
    if existing_block is not None:
        raise BookingConflictError(
            "Выбранный интервал времени недоступен у данного мастера"
        )


async def get_or_update_client_user(
    session: AsyncSession,
    user: User | None,
    client_telegram_id: int,
    clean_name: str,
    clean_phone: str,
) -> User:
    if not user:
        user = User(
            telegram_id=client_telegram_id,
            full_name=clean_name,
            phone=clean_phone,
            role="admin" if settings.is_admin(client_telegram_id) else "client",
        )
        session.add(user)
        await session.flush()
        return user

    if (
        user.telegram_id < 0
        and user.phone
        and clean_phone
        and canonical_phone_digits(user.phone) != canonical_phone_digits(clean_phone)
    ):
        raise ValueError("Конфликт виртуального профиля клиента: номер телефона не совпадает")

    # Protect admin and master profiles from being overwritten with client details
    if not settings.is_admin(user.telegram_id) and user.role not in ("admin", "master"):
        if clean_name and user.full_name != clean_name:
            user.full_name = clean_name
        if clean_phone and user.phone != clean_phone:
            user.phone = clean_phone
        await session.flush()
    return user


async def find_master_slot_conflict(
    session: AsyncSession,
    master_id: int,
    booking: Booking,
) -> tuple[Booking | None, BlockedInterval | None]:
    """Return any overlapping active booking or blocked interval for the master."""
    conflict = (
        await session.execute(
            select(Booking).where(
                Booking.id != booking.id,
                Booking.master_id == master_id,
                Booking.booking_date == booking.booking_date,
                Booking.status.in_(ACTIVE_BOOKING_STATUSES),
                Booking.start_time < booking.end_time,
                Booking.end_time > booking.start_time,
            )
        )
    ).scalars().first()
    if conflict is not None:
        return conflict, None

    blocked = (
        await session.execute(
            select(BlockedInterval).where(
                BlockedInterval.master_id == master_id,
                BlockedInterval.booking_date == booking.booking_date,
                BlockedInterval.start_time < booking.end_time,
                BlockedInterval.end_time > booking.start_time,
            )
        )
    ).scalars().first()
    return None, blocked


def build_booking_entity(
    *,
    user: User,
    master: Master,
    service: Any,
    booking_date: date,
    start_time: time,
    end_time: time,
    is_any_master: bool,
    auto_confirm: bool,
    clean_name: str,
    clean_phone: str,
    clean_comment: str | None,
    now_salon: datetime,
    now_utc: datetime,
) -> Booking:
    """Build a new Booking ORM instance with assignment deadline and initial status."""
    deadline, deadline_zone = (
        calculate_assignment_deadline(booking_date, start_time, now_salon=now_salon)
        if (not auto_confirm) and is_any_master
        else (None, None)
    )
    return Booking(
        client_user_id=user.id,
        master_id=master.id,
        service_id=service.id,
        booking_date=booking_date,
        start_time=start_time,
        end_time=end_time,
        price=to_money(service.price),
        status="confirmed" if auto_confirm else "pending",
        is_any_master=is_any_master,
        assignment_deadline=deadline,
        deadline_tz=deadline_zone,
        client_name=clean_name,
        client_phone=clean_phone,
        comment=clean_comment,
        created_at=now_utc,
        confirmed_at=now_utc if auto_confirm else None,
    )


def enqueue_booking_creation_records(
    session: AsyncSession,
    booking: Booking,
    *,
    client_telegram_id: int,
    outbox_event_type: str | None,
    actor_admin_id: int | None,
    auto_confirm: bool,
    idempotency_key: str | None,
    idempotency_hash: str | None,
    master_id: int,
    now_utc: datetime,
    existing_idem: IdempotencyRecord | None,
) -> NotificationOutbox | None:
    """Add outbox notification and idempotency record after flushing the new booking."""
    outbox_entry: NotificationOutbox | None = None
    if outbox_event_type:
        outbox_payload: dict[str, Any] = {
            "client_telegram_id": client_telegram_id,
            "booking_date": booking.booking_date.isoformat(),
            "start_time": booking.start_time.strftime("%H:%M"),
            "master_id": master_id,
        }
        if actor_admin_id is not None:
            outbox_payload["actor_admin_id"] = actor_admin_id
        if auto_confirm:
            outbox_payload["confirmed_at"] = format_utc_iso(now_utc)
        outbox_entry = add_outbox_event(session, outbox_event_type, booking.id, outbox_payload)

    if idempotency_key:
        if existing_idem is not None:
            existing_idem.booking_id = booking.id
            existing_idem.request_hash = idempotency_hash or ""
        else:
            session.add(
                IdempotencyRecord(
                    scope="create_booking",
                    actor_telegram_id=client_telegram_id,
                    idempotency_key=idempotency_key,
                    request_hash=idempotency_hash or "",
                    booking_id=booking.id,
                    response_json="{}",
                )
            )
    return outbox_entry
