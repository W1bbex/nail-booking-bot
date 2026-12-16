import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.booking_lock import booking_lock
from core.config import (
    convert_salon_naive_datetime,
    get_salon_now,
    get_salon_timezone,
    is_valid_salon_local_datetime,
    salon_local_to_utc,
    settings,
)
from core.exceptions import BookingConflictError, DomainPermissionError, EntityNotFoundError
from core.logger import setup_logger
from core.models import (
    ACTIVE_BOOKING_STATUSES,
    BlockedInterval,
    Booking,
    IdempotencyRecord,
    Master,
    NotificationOutbox,
    Service,
    User,
    build_booking_version_token,
    to_money,
)
from core.schedule_service import get_masters_sorted_by_daily_load
from core.security import canonical_phone_digits, deterministic_virtual_telegram_id, normalize_phone
from core.slot_service import (
    DST_INTERVAL_ERROR,
    OUTSIDE_HOURS_ERROR,
    get_available_slots,
    resolve_booking_interval_end,
)
from core.sqlite_errors import matches_sqlite_constraint

logger = setup_logger("booking_service")


@dataclass(frozen=True, slots=True)
class BookingMutationResult:
    booking: Booking
    outbox_id: Optional[int] = None
    changed: bool = True
    idempotent_replay: bool = False


@dataclass(frozen=True, slots=True)
class MasterActionResult:
    ok: bool
    message: str
    booking: Optional[Booking] = None
    outbox_id: Optional[int] = None
    changed: bool = False
    stale_card: bool = False


def _is_client_overlap_integrity_error(exc: IntegrityError) -> bool:
    return matches_sqlite_constraint(
        exc, sqlite3.SQLITE_CONSTRAINT_TRIGGER, "BOOKING_CLIENT_INTERVAL_OVERLAP"
    )


def _is_active_slot_integrity_error(exc: IntegrityError) -> bool:
    return (
        matches_sqlite_constraint(
            exc, sqlite3.SQLITE_CONSTRAINT_TRIGGER, "BOOKING_MASTER_INTERVAL_OVERLAP"
        )
        or matches_sqlite_constraint(
            exc, sqlite3.SQLITE_CONSTRAINT_TRIGGER, "BOOKING_BLOCKED_INTERVAL_OVERLAP"
        )
        or matches_sqlite_constraint(
            exc,
            sqlite3.SQLITE_CONSTRAINT_UNIQUE,
            "UNIQUE constraint failed: bookings.master_id, bookings.booking_date, bookings.start_time",
        )
    )


def _mask_phone(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) >= 6:
        return f"+{digits[:2]}***{digits[-2:]}"
    return "***"


def _normalize_utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _next_confirmed_at(previous: Optional[datetime]) -> datetime:
    now_utc = datetime.now(timezone.utc)
    if previous is not None:
        prev_naive = _normalize_utc_datetime(previous)
        now_naive = _normalize_utc_datetime(now_utc)
        if now_naive <= prev_naive:
            return (prev_naive + timedelta(microseconds=1)).replace(tzinfo=timezone.utc)
    return now_utc


def _format_utc_iso(value: datetime) -> str:
    return _normalize_utc_datetime(value).isoformat(timespec="microseconds")


def _add_outbox_event(
    session: AsyncSession,
    event_type: str,
    booking_id: int,
    payload: Optional[Dict[str, Any]] = None,
) -> NotificationOutbox:
    entry = NotificationOutbox(
        event_type=event_type,
        booking_id=booking_id,
        payload_json=json.dumps(payload or {}, ensure_ascii=False),
        status="pending",
    )
    session.add(entry)
    return entry


async def resolve_manual_client_telegram_id(session: AsyncSession, phone: str) -> int:
    """Finds an existing client by normalized phone or allocates a collision-free virtual ID."""
    clean_phone = (phone or "").strip()
    norm_phone = normalize_phone(clean_phone)
    target_digits = canonical_phone_digits(clean_phone)

    phone_candidates = {p for p in (norm_phone, clean_phone) if p}
    if len(target_digits) == 11 and target_digits.startswith("7"):
        phone_candidates.add("8" + target_digits[1:])
        phone_candidates.add(target_digits)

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
        users_with_phone = (
            await session.execute(
                select(User)
                .where(User.telegram_id < 0, User.phone.is_not(None))
                .order_by(User.id.asc())
            )
        ).scalars().all()
        for existing_user in users_with_phone:
            if canonical_phone_digits(existing_user.phone or "") == target_digits:
                return existing_user.telegram_id

    seed_phone = norm_phone or clean_phone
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

    raise ValueError("Не удалось выделить уникальный виртуальный ID клиента")


def _parse_declined_master_ids(raw: Optional[str]) -> List[int]:
    return [int(x) for x in (raw or "").split(",") if x.strip().isdigit()]


async def get_booking_with_relations(
    session: AsyncSession,
    booking_id: int,
    *,
    refresh: bool = False,
) -> Optional[Booking]:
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


async def list_bookings(
    session: AsyncSession,
    *,
    status_filter: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> List[Booking]:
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


async def list_bookings_for_date(session: AsyncSession, target_date: date) -> List[Booking]:
    res = await session.execute(
        select(Booking)
        .options(selectinload(Booking.master), selectinload(Booking.service))
        .where(Booking.booking_date == target_date)
        .order_by(Booking.start_time)
    )
    return list(res.scalars().all())


async def list_client_bookings(session: AsyncSession, client_user_id: int) -> List[Booking]:
    res = await session.execute(
        select(Booking)
        .options(selectinload(Booking.service), selectinload(Booking.master))
        .where(Booking.client_user_id == client_user_id)
        .order_by(desc(Booking.booking_date), desc(Booking.start_time))
    )
    return list(res.scalars().all())


async def list_client_bookings_by_telegram_id(session: AsyncSession, telegram_id: int) -> List[Booking]:
    user = (
        await session.execute(select(User).where(User.telegram_id == telegram_id))
    ).scalar_one_or_none()
    if user is None:
        return []
    return await list_client_bookings(session, user.id)


def _current_salon_tz_name() -> str:
    return str(settings.salon.get("timezone") or "Europe/Moscow")


def _is_deadline_expired(
    deadline: Optional[datetime],
    deadline_tz: Optional[str],
    now_salon: Optional[datetime] = None,
) -> bool:
    """Compare a stored naive salon-local deadline against current time, handling timezone shifts."""
    if deadline is None:
        return False
    cur_tz = _current_salon_tz_name()
    cur_now = now_salon or get_salon_now()
    if cur_now.tzinfo is None:
        cur_now = cur_now.replace(tzinfo=get_salon_timezone(cur_tz))
    anchored = deadline
    if anchored.tzinfo is None:
        anchored = anchored.replace(tzinfo=get_salon_timezone(deadline_tz or cur_tz))
    return anchored.astimezone(timezone.utc) <= cur_now.astimezone(timezone.utc)


async def rebase_active_deadlines_for_timezone(
    session: AsyncSession,
    old_tz_name: str,
    new_tz_name: str,
) -> int:
    """Re-anchor open assignment and reassign deadlines after a studio timezone change."""
    async with booking_lock:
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


def _store_elapsed_deadline(
    now_salon: datetime, minutes: int, *, latest: Optional[datetime] = None
) -> Tuple[datetime, str]:
    tz_name = _current_salon_tz_name()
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
    return _store_elapsed_deadline(now_m, timeout_mins, latest=latest)


async def _find_idempotent_replay(
    session: AsyncSession,
    client_telegram_id: int,
    idempotency_key: Optional[str],
    idempotency_hash: Optional[str],
) -> Tuple[Optional[IdempotencyRecord], Optional[Booking]]:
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
    if idempotency_hash and existing_idem.request_hash != idempotency_hash:
        raise BookingConflictError(
            "Ключ идемпотентности уже использован с другими параметрами записи"
        )
    if existing_idem.booking_id is not None:
        existing_booking = await get_booking_with_relations(session, existing_idem.booking_id)
        if existing_booking is not None:
            return existing_idem, existing_booking
    return existing_idem, None


def _validate_booking_time_window(
    booking_date: date,
    start_time: time,
    end_time: time,
    *,
    ignore_lead_time: bool,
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
    if offset_minutes < 0 or offset_minutes % slot_step != 0 or start_time.second != 0:
        raise ValueError(f"Время записи должно быть кратно шагу слота ({slot_step} мин)")

    now_moscow = get_salon_now()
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


async def _ensure_client_has_no_overlap(
    session: AsyncSession,
    client_telegram_id: int,
    booking_date: date,
    start_time: time,
    end_time: time,
    *,
    exclude_booking_id: Optional[int] = None,
) -> Optional[User]:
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


def _ensure_service_offer_matches(
    service: Service,
    expected_price: Optional[float] = None,
    expected_duration_minutes: Optional[int] = None,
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


async def _resolve_booking_master(
    session: AsyncSession,
    master_id: int,
    service_id: int,
    booking_date: date,
    start_time: time,
    *,
    ignore_lead_time: bool,
    exclude_master_ids: Optional[Sequence[int]] = None,
    exclude_booking_id: Optional[int] = None,
) -> Tuple[Master, bool]:
    is_any_master = not master_id
    excluded_set = set(exclude_master_ids or ())
    if not master_id:
        all_masters = await get_masters_sorted_by_daily_load(session, booking_date)
        st_str = start_time.strftime("%H:%M")
        now_override = get_salon_now()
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


async def _ensure_master_interval_free(
    session: AsyncSession,
    master: Master,
    booking_date: date,
    start_time: time,
    end_time: time,
    *,
    exclude_booking_id: Optional[int] = None,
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


async def _get_or_update_client_user(
    session: AsyncSession,
    user: Optional[User],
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


@dataclass(frozen=True, kw_only=True, slots=True)
class BookingRequest:
    client_telegram_id: int
    client_name: str
    client_phone: str
    master_id: int
    service_id: int
    booking_date: date
    start_time: time
    comment: Optional[str] = None
    expected_price: Optional[float] = None
    expected_duration_minutes: Optional[int] = None


@dataclass(frozen=True, kw_only=True, slots=True)
class BookingOptions:
    ignore_lead_time: bool = False
    outbox_event_type: Optional[str] = "booking_created"
    idempotency_key: Optional[str] = None
    idempotency_hash: Optional[str] = None
    auto_confirm: bool = False
    actor_admin_id: Optional[int] = None


async def create_booking(
    session: AsyncSession,
    client_telegram_id: int,
    client_name: str,
    client_phone: str,
    master_id: int,
    service_id: int,
    booking_date: date,
    start_time: time,
    comment: Optional[str] = None,
    ignore_lead_time: bool = False,
    outbox_event_type: Optional[str] = "booking_created",
    idempotency_key: Optional[str] = None,
    idempotency_hash: Optional[str] = None,
    auto_confirm: bool = False,
    actor_admin_id: Optional[int] = None,
    expected_price: Optional[float] = None,
    expected_duration_minutes: Optional[int] = None,
) -> BookingMutationResult:
    """Compatibility entry point for callers using the original flat argument list."""
    return await create_booking_from_request(
        session,
        BookingRequest(
            client_telegram_id=client_telegram_id,
            client_name=client_name,
            client_phone=client_phone,
            master_id=master_id,
            service_id=service_id,
            booking_date=booking_date,
            start_time=start_time,
            comment=comment,
            expected_price=expected_price,
            expected_duration_minutes=expected_duration_minutes,
        ),
        BookingOptions(
            ignore_lead_time=ignore_lead_time,
            outbox_event_type=outbox_event_type,
            idempotency_key=idempotency_key,
            idempotency_hash=idempotency_hash,
            auto_confirm=auto_confirm,
            actor_admin_id=actor_admin_id,
        ),
    )


async def create_booking_from_request(
    session: AsyncSession,
    request: BookingRequest,
    options: BookingOptions = BookingOptions(),
) -> BookingMutationResult:
    client_telegram_id = request.client_telegram_id
    booking_date, start_time = request.booking_date, request.start_time
    comment = request.comment
    auto_confirm = options.auto_confirm
    async with booking_lock:
        existing_idem, existing_booking = await _find_idempotent_replay(
            session, client_telegram_id, options.idempotency_key, options.idempotency_hash
        )
        if existing_booking is not None:
            return BookingMutationResult(
                booking=existing_booking,
                outbox_id=None,
                changed=False,
                idempotent_replay=True,
            )

        service = (await session.execute(
            select(Service).where(
                Service.id == request.service_id,
                Service.is_active.is_(True),
                Service.archived_at.is_(None),
            )
        )).scalar_one_or_none()
        if not service:
            raise EntityNotFoundError("Услуга не найдена или не активна")
        _ensure_service_offer_matches(service, request.expected_price, request.expected_duration_minutes)

        end_time = resolve_booking_interval_end(booking_date, start_time, service.duration_minutes)
        _validate_booking_time_window(
            booking_date, start_time, end_time, ignore_lead_time=options.ignore_lead_time
        )
        user = await _ensure_client_has_no_overlap(
            session, client_telegram_id, booking_date, start_time, end_time
        )
        master, is_any_master = await _resolve_booking_master(
            session,
            request.master_id,
            request.service_id,
            booking_date,
            start_time,
            ignore_lead_time=options.ignore_lead_time,
        )
        await _ensure_master_interval_free(session, master, booking_date, start_time, end_time)

        clean_name = request.client_name.strip() or "Гость"
        raw_phone = request.client_phone.strip()
        clean_phone = normalize_phone(raw_phone) or raw_phone
        user = await _get_or_update_client_user(
            session, user, client_telegram_id, clean_name, clean_phone
        )

        now_utc = datetime.now(timezone.utc)
        has_deadline = (not auto_confirm) and is_any_master
        deadline, deadline_zone = (
            calculate_assignment_deadline(booking_date, start_time) if has_deadline else (None, None)
        )
        clean_comment = comment.strip() if isinstance(comment, str) else None
        booking = Booking(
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
            comment=clean_comment or None,
            created_at=now_utc,
            confirmed_at=now_utc if auto_confirm else None,
        )
        master_name = master.full_name
        session.add(booking)
        outbox_entry: Optional[NotificationOutbox] = None
        try:
            await session.flush()
            if options.outbox_event_type:
                outbox_payload: Dict[str, Any] = {"client_telegram_id": client_telegram_id}
                if options.actor_admin_id is not None:
                    outbox_payload["actor_admin_id"] = options.actor_admin_id
                if auto_confirm:
                    outbox_payload["master_id"] = master.id
                    outbox_payload["confirmed_at"] = _format_utc_iso(now_utc)
                outbox_entry = _add_outbox_event(session, options.outbox_event_type, booking.id, outbox_payload)
            if options.idempotency_key:
                if existing_idem is not None:
                    existing_idem.booking_id = booking.id
                    existing_idem.request_hash = options.idempotency_hash or ""
                else:
                    session.add(
                        IdempotencyRecord(
                            scope="create_booking",
                            actor_telegram_id=client_telegram_id,
                            idempotency_key=options.idempotency_key,
                            request_hash=options.idempotency_hash or "",
                            booking_id=booking.id,
                            response_json="{}",
                        )
                    )
            await session.commit()
        except IntegrityError as e:
            await session.rollback()
            if _is_client_overlap_integrity_error(e):
                raise BookingConflictError(
                    f"У вас уже есть активная запись на {start_time.strftime('%H:%M')} — "
                    f"{end_time.strftime('%H:%M')}"
                )
            if _is_active_slot_integrity_error(e):
                raise BookingConflictError(
                    f"Выбранное время ({start_time.strftime('%H:%M')} — {end_time.strftime('%H:%M')}) "
                    f"уже занято другим клиентом у мастера {master_name}"
                )
            sqlite_err_name = getattr(getattr(e, "orig", None), "sqlite_errorname", None)
            logger.error(
                f"Неожиданная ошибка целостности БД при создании брони ({type(e).__name__}: {sqlite_err_name})"
            )
            raise
        await session.refresh(booking)

        logger.info(
            f"Booking created #{booking.id}: user_id={user.id} (phone={_mask_phone(clean_phone)}) -> "
            f"master_id={master.id}, service_id={service.id}, "
            f"date={booking_date}, {start_time:%H:%M}-{end_time:%H:%M}"
        )
        return BookingMutationResult(
            booking=booking,
            outbox_id=outbox_entry.id if outbox_entry is not None else None,
        )


def get_client_cancel_block_reason(
    booking: Booking,
    *,
    now_salon: Optional[datetime] = None,
) -> Optional[str]:
    """Return a Russian reason when a client cannot cancel the booking right now, else None."""
    if booking.status in ("cancelled_by_client", "cancelled_by_admin"):
        return "Запись уже была отменена ранее"
    if booking.status == "completed":
        return "Нельзя отменить уже завершённый визит"
    if booking.status not in ACTIVE_BOOKING_STATUSES:
        return f"Нельзя отменить запись в статусе '{booking.status}'"

    allow_hours = int(settings.booking.get("allow_client_cancel_hours", 2))
    booking_dt = datetime.combine(booking.booking_date, booking.start_time)
    current = now_salon or get_salon_now()
    if (booking_dt - current) < timedelta(hours=allow_hours):
        return f"Самостоятельная отмена записи возможна не позднее чем за {allow_hours} ч. до визита"
    return None


async def cancel_booking(
    session: AsyncSession,
    booking_id: int,
    actor_telegram_id: int,
    is_admin_action: bool = False,
    outbox_payload: Optional[Dict[str, Any]] = None,
    enqueue_outbox: bool = True,
    expected_version: Optional[str] = None,
) -> BookingMutationResult:
    async with booking_lock:
        res = await session.execute(
            select(Booking)
            .options(selectinload(Booking.client_user), selectinload(Booking.master), selectinload(Booking.service))
            .where(Booking.id == booking_id)
        )
        booking = res.scalar_one_or_none()
        if not booking:
            raise EntityNotFoundError("Запись не найдена")

        if booking.status in ["cancelled_by_client", "cancelled_by_admin"]:
            raise ValueError("Запись уже была отменена ранее")

        if booking.status == "completed":
            raise ValueError("Нельзя отменить уже завершённый визит")

        if expected_version is not None and build_booking_version_token(booking) != expected_version:
            raise BookingConflictError(
                "Параметры записи изменились (например, визит был перенесён). Откройте список записей заново."
            )

        is_admin_actor = bool(is_admin_action or settings.is_admin(actor_telegram_id))
        if is_admin_actor:
            booking.status = "cancelled_by_admin"
        else:
            # Client check
            if not booking.client_user or booking.client_user.telegram_id != actor_telegram_id:
                raise DomainPermissionError("Вы можете отменять только свои собственные записи")

            # Cancellation deadline check
            cancel_block_reason = get_client_cancel_block_reason(booking)
            if cancel_block_reason is not None:
                raise ValueError(cancel_block_reason)

            booking.status = "cancelled_by_client"

        outbox_entry: Optional[NotificationOutbox] = None
        if enqueue_outbox:
            actor_role = "admin" if is_admin_actor else "client"
            event_payload = (
                dict(outbox_payload)
                if outbox_payload is not None
                else {
                    "actor_role": actor_role,
                    "alert_admins": not is_admin_actor,
                    "alert_client": True,
                    "sync_cards": True,
                }
            )
            outbox_entry = _add_outbox_event(session, "booking_cancelled", booking.id, event_payload)

        await session.commit()
        await session.refresh(booking, attribute_names=["status"])
        logger.info(f"Booking #{booking.id} cancelled. New status: {booking.status}")
        return BookingMutationResult(
            booking=booking,
            outbox_id=outbox_entry.id if outbox_entry is not None else None,
        )


async def confirm_booking(
    session: AsyncSession,
    booking_id: int,
    admin_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
    sync_cards: bool = True,
) -> BookingMutationResult:
    if not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Действие разрешено только администратору или мастеру")

    async with booking_lock:
        res = await session.execute(
            select(Booking)
            .options(selectinload(Booking.client_user), selectinload(Booking.master), selectinload(Booking.service))
            .where(Booking.id == booking_id)
        )
        booking = res.scalar_one_or_none()
        if not booking:
            raise EntityNotFoundError("Запись не найдена")

        if booking.status == "confirmed":
            return BookingMutationResult(booking=booking, outbox_id=None, changed=False)

        if booking.status != "pending":
            raise ValueError(f"Невозможно подтвердить запись в статусе '{booking.status}'")

        if datetime.combine(booking.booking_date, booking.start_time) <= get_salon_now():
            raise ValueError("Нельзя подтвердить просроченную запись после времени её начала")

        confirmed_at = _next_confirmed_at(booking.confirmed_at)
        booking.status = "confirmed"
        booking.confirmed_at = confirmed_at
        booking.assignment_deadline = None
        booking.client_reassign_deadline = None
        booking.deadline_tz = None
        outbox_entry: Optional[NotificationOutbox] = None
        if enqueue_outbox:
            outbox_entry = _add_outbox_event(
                session,
                "booking_confirmed",
                booking.id,
                {
                    "master_id": booking.master_id,
                    "confirmed_at": _format_utc_iso(confirmed_at),
                    "sync_cards": sync_cards,
                },
            )
        await session.commit()
        await session.refresh(booking, attribute_names=["status", "confirmed_at", "assignment_deadline", "client_reassign_deadline"])
        logger.info(f"Booking #{booking.id} confirmed by admin {admin_telegram_id}")
        return BookingMutationResult(
            booking=booking,
            outbox_id=outbox_entry.id if outbox_entry is not None else None,
            changed=True,
        )


async def complete_booking(
    session: AsyncSession,
    booking_id: int,
    admin_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
) -> BookingMutationResult:
    if not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Действие разрешено только администратору или мастеру")

    async with booking_lock:
        res = await session.execute(
            select(Booking)
            .options(selectinload(Booking.client_user), selectinload(Booking.master), selectinload(Booking.service))
            .where(Booking.id == booking_id)
        )
        booking = res.scalar_one_or_none()
        if not booking:
            raise EntityNotFoundError("Запись не найдена")

        if booking.status not in ("confirmed", "pending"):
            raise ValueError(f"Невозможно завершить запись в статусе '{booking.status}'")

        if datetime.combine(booking.booking_date, booking.start_time) > get_salon_now():
            raise ValueError("Нельзя завершить визит раньше времени его начала")

        booking.status = "completed"
        outbox_entry: Optional[NotificationOutbox] = None
        if enqueue_outbox:
            outbox_entry = _add_outbox_event(session, "booking_completed", booking.id, {"sync_cards": True})
        await session.commit()
        await session.refresh(booking, attribute_names=["status"])
        logger.info(f"Booking #{booking.id} marked as completed by admin {admin_telegram_id}")
        return BookingMutationResult(
            booking=booking,
            outbox_id=outbox_entry.id if outbox_entry is not None else None,
        )
