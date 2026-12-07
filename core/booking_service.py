import json
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.booking_lock import booking_lock
from core.config import get_salon_now, settings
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
    to_money,
)
from core.schedule_service import get_free_active_masters, get_masters_sorted_by_daily_load
from core.security import canonical_phone_digits, deterministic_virtual_telegram_id, normalize_phone
from core.slot_service import add_minutes, get_available_slots
from core.sqlite_errors import matches_sqlite_constraint

logger = setup_logger("booking_service")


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
        phone_candidates.add("+8" + target_digits[1:])
        phone_candidates.add(target_digits)

    if phone_candidates:
        existing_client = (
            await session.execute(
                select(User)
                .where(User.phone.in_(phone_candidates))
                .order_by((User.telegram_id > 0).desc(), User.id.asc())
            )
        ).scalars().first()
        if existing_client is not None:
            return existing_client.telegram_id

    if target_digits:
        users_with_phone = (
            await session.execute(
                select(User)
                .where(User.phone.is_not(None))
                .order_by((User.telegram_id > 0).desc(), User.id.asc())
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


async def get_booking_with_relations(session: AsyncSession, booking_id: int) -> Optional[Booking]:
    res = await session.execute(
        select(Booking)
        .options(
            selectinload(Booking.client_user),
            selectinload(Booking.master),
            selectinload(Booking.service),
        )
        .where(Booking.id == booking_id)
    )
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


async def list_client_bookings(session: AsyncSession, client_user_id: int) -> List[Booking]:
    res = await session.execute(
        select(Booking)
        .options(selectinload(Booking.service), selectinload(Booking.master))
        .where(Booking.client_user_id == client_user_id)
        .order_by(desc(Booking.booking_date), desc(Booking.start_time))
    )
    return list(res.scalars().all())


def calculate_assignment_deadline(booking_date: date, start_time: Optional[time] = None) -> datetime:
    now_m = get_salon_now()
    if booking_date == now_m.date():
        timeout_mins = int(settings.salon.get("timeout_today_minutes", 10))
    else:
        timeout_mins = int(settings.salon.get("timeout_future_minutes", 30))
    deadline = now_m + timedelta(minutes=timeout_mins)
    if start_time is not None:
        visit_start = datetime.combine(booking_date, start_time)
        return min(deadline, visit_start)
    return deadline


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
            setattr(existing_booking, "_idempotent_replay", True)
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
        raise ValueError("Выбранное время выходит за рамки рабочего графика студии")

    slot_step = int(settings.booking.get("slot_step_minutes", 30))
    if slot_step <= 0:
        raise ValueError("Шаг слота (slot_step_minutes) должен быть больше 0")
    offset_minutes = (start_time.hour - start_hour) * 60 + start_time.minute
    if offset_minutes < 0 or offset_minutes % slot_step != 0 or start_time.second != 0:
        raise ValueError(f"Время записи должно быть кратно шагу слота ({slot_step} мин)")

    now_moscow = get_salon_now()
    slot_dt = datetime.combine(booking_date, start_time)
    if booking_date < now_moscow.date() or (booking_date == now_moscow.date() and slot_dt < now_moscow):
        raise ValueError("Нельзя записаться на прошедшее время")

    if not ignore_lead_time:
        min_lead_minutes = int(settings.booking.get("min_lead_minutes", 30))
        earliest_allowed = now_moscow + timedelta(minutes=min_lead_minutes)
        if slot_dt < earliest_allowed:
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
) -> Optional[User]:
    user = (
        await session.execute(select(User).where(User.telegram_id == client_telegram_id))
    ).scalar_one_or_none()
    if user is None:
        return None
    client_overlap = (
        await session.execute(
            select(Booking).where(
                Booking.client_user_id == user.id,
                Booking.booking_date == booking_date,
                Booking.status.in_(ACTIVE_BOOKING_STATUSES),
                Booking.start_time < end_time,
                Booking.end_time > start_time,
            )
        )
    ).scalars().first()
    if client_overlap is not None:
        raise BookingConflictError(
            f"У вас уже есть активная запись на {start_time.strftime('%H:%M')} — "
            f"{end_time.strftime('%H:%M')}"
        )
    return user


async def _resolve_booking_master(
    session: AsyncSession,
    master_id: int,
    service_id: int,
    booking_date: date,
    start_time: time,
    *,
    ignore_lead_time: bool,
) -> Tuple[Master, bool]:
    is_any_master = not master_id
    if not master_id:
        all_masters = await get_masters_sorted_by_daily_load(session, booking_date)
        st_str = start_time.strftime("%H:%M")
        now_override = get_salon_now()
        for cand in all_masters:
            cand_slots = await get_available_slots(
                session=session,
                master_id=cand.id,
                service_id=service_id,
                target_date=booking_date,
                now_override=now_override,
                ignore_lead_time=ignore_lead_time,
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
) -> None:
    existing_conflict = (
        await session.execute(
            select(Booking).where(
                Booking.master_id == master.id,
                Booking.booking_date == booking_date,
                Booking.status.in_(ACTIVE_BOOKING_STATUSES),
                Booking.start_time < end_time,
                Booking.end_time > start_time,
            )
        )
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
            f"Интервал времени заблокирован мастером ({existing_block.reason or 'перерыв'})"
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
) -> Booking:
    async with booking_lock:
        existing_idem, existing_booking = await _find_idempotent_replay(
            session, client_telegram_id, idempotency_key, idempotency_hash
        )
        if existing_booking is not None:
            return existing_booking

        service = (await session.execute(
            select(Service).where(
                Service.id == service_id,
                Service.is_active.is_(True),
                Service.archived_at.is_(None),
            )
        )).scalar_one_or_none()
        if not service:
            raise EntityNotFoundError("Услуга не найдена или не активна")

        end_time = add_minutes(start_time, service.duration_minutes)
        _validate_booking_time_window(
            booking_date, start_time, end_time, ignore_lead_time=ignore_lead_time
        )
        user = await _ensure_client_has_no_overlap(
            session, client_telegram_id, booking_date, start_time, end_time
        )
        master, is_any_master = await _resolve_booking_master(
            session,
            master_id,
            service_id,
            booking_date,
            start_time,
            ignore_lead_time=ignore_lead_time,
        )
        await _ensure_master_interval_free(session, master, booking_date, start_time, end_time)

        clean_name = client_name.strip() or "Гость"
        raw_phone = client_phone.strip()
        clean_phone = normalize_phone(raw_phone) or raw_phone
        user = await _get_or_update_client_user(
            session, user, client_telegram_id, clean_name, clean_phone
        )

        now_utc = datetime.now(timezone.utc)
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
            assignment_deadline=None if auto_confirm else (calculate_assignment_deadline(booking_date, start_time) if is_any_master else None),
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
            if outbox_event_type:
                outbox_payload: Dict[str, Any] = {"client_telegram_id": client_telegram_id}
                if actor_admin_id is not None:
                    outbox_payload["actor_admin_id"] = actor_admin_id
                outbox_entry = _add_outbox_event(session, outbox_event_type, booking.id, outbox_payload)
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
            await session.commit()
        except IntegrityError as e:
            await session.rollback()
            if _is_active_slot_integrity_error(e):
                raise BookingConflictError(
                    f"Выбранное время ({start_time.strftime('%H:%M')} — {end_time.strftime('%H:%M')}) "
                    f"уже занято другим клиентом у мастера {master_name}"
                )
            logger.error(f"Неожиданная ошибка целостности базы данных при создании брони: {e}")
            raise
        await session.refresh(booking)
        setattr(booking, "_outbox_id", outbox_entry.id if outbox_entry is not None else None)

        logger.info(
            f"Booking created #{booking.id}: user_id={user.id} (phone={_mask_phone(clean_phone)}) -> "
            f"master_id={master.id}, service_id={service.id}, "
            f"date={booking_date}, {start_time:%H:%M}-{end_time:%H:%M}"
        )
        return booking


async def cancel_booking(
    session: AsyncSession,
    booking_id: int,
    actor_telegram_id: int,
    is_admin_action: bool = False,
    outbox_payload: Optional[Dict[str, Any]] = None,
    enqueue_outbox: bool = True,
) -> Booking:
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

        is_admin_actor = bool(is_admin_action or settings.is_admin(actor_telegram_id))
        if is_admin_actor:
            booking.status = "cancelled_by_admin"
        else:
            # Client check
            if not booking.client_user or booking.client_user.telegram_id != actor_telegram_id:
                raise DomainPermissionError("Вы можете отменять только свои собственные записи")

            # Cancellation deadline check
            allow_hours = int(settings.booking.get("allow_client_cancel_hours", 2))
            booking_dt = datetime.combine(booking.booking_date, booking.start_time)
            now_moscow = get_salon_now()
            if (booking_dt - now_moscow) < timedelta(hours=allow_hours):
                raise ValueError(
                    f"Самостоятельная отмена записи возможна не позднее чем за {allow_hours} ч. до визита"
                )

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
        setattr(booking, "_outbox_id", outbox_entry.id if outbox_entry is not None else None)
        logger.info(f"Booking #{booking.id} cancelled. New status: {booking.status}")
        return booking


async def confirm_booking(
    session: AsyncSession,
    booking_id: int,
    admin_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
    sync_cards: bool = True,
) -> Booking:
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
            setattr(booking, "_just_confirmed", False)
            return booking

        if booking.status != "pending":
            raise ValueError(f"Невозможно подтвердить запись в статусе '{booking.status}'")

        booking.status = "confirmed"
        booking.confirmed_at = datetime.now(timezone.utc)
        booking.assignment_deadline = None
        booking.client_reassign_deadline = None
        outbox_entry: Optional[NotificationOutbox] = None
        if enqueue_outbox:
            outbox_entry = _add_outbox_event(session, "booking_confirmed", booking.id, {"sync_cards": sync_cards})
        await session.commit()
        await session.refresh(booking, attribute_names=["status", "confirmed_at", "assignment_deadline", "client_reassign_deadline"])
        setattr(booking, "_just_confirmed", True)
        setattr(booking, "_outbox_id", outbox_entry.id if outbox_entry is not None else None)
        logger.info(f"Booking #{booking.id} confirmed by admin {admin_telegram_id}")
        return booking


async def complete_booking(
    session: AsyncSession,
    booking_id: int,
    admin_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
) -> Booking:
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

        booking.status = "completed"
        outbox_entry: Optional[NotificationOutbox] = None
        if enqueue_outbox:
            outbox_entry = _add_outbox_event(session, "booking_completed", booking.id, {"sync_cards": True})
        await session.commit()
        await session.refresh(booking, attribute_names=["status"])
        setattr(booking, "_outbox_id", outbox_entry.id if outbox_entry is not None else None)
        logger.info(f"Booking #{booking.id} marked as completed by admin {admin_telegram_id}")
        return booking


async def claim_booking_by_master(
    session: AsyncSession,
    booking_id: int,
    master_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
) -> tuple[bool, str, Optional[Booking]]:
    async with booking_lock:
        master = (await session.execute(
            select(Master).where(
                Master.telegram_id == master_telegram_id,
                Master.is_active.is_(True),
                Master.archived_at.is_(None),
            )
        )).scalar_one_or_none()
        if not master:
            return False, "Вы не зарегистрированы как мастер студии", None

        booking = (await session.execute(
            select(Booking)
            .options(
                selectinload(Booking.client_user),
                selectinload(Booking.master),
                selectinload(Booking.service),
            )
            .where(Booking.id == booking_id)
        )).scalar_one_or_none()
        if not booking:
            return False, "Запись не найдена", None

        if booking.status == "confirmed":
            if booking.master_id == master.id:
                setattr(booking, "_just_claimed", False)
                return True, "Вы уже приняли эту запись", booking
            other_name = booking.master.full_name if booking.master else "другим мастером"
            return False, f"Заказ уже принят мастером {other_name}", booking

        if booking.status != "pending":
            return False, f"Невозможно принять заказ в статусе '{booking.status}'", booking

        if not booking.is_any_master and booking.master_id != master.id:
            return False, "Заказ оформлен к конкретному мастеру", booking

        if master.id in _parse_declined_master_ids(booking.declined_master_ids):
            return False, "Вы ранее отказались от этой заявки", booking

        # Check master conflict
        conflict = (await session.execute(
            select(Booking).where(
                Booking.id != booking.id,
                Booking.master_id == master.id,
                Booking.booking_date == booking.booking_date,
                Booking.status.in_(ACTIVE_BOOKING_STATUSES),
                Booking.start_time < booking.end_time,
                Booking.end_time > booking.start_time,
            )
        )).scalars().first()
        if conflict:
            return False, "У вас уже есть другая запись в это время", booking

        blocked = (await session.execute(
            select(BlockedInterval).where(
                BlockedInterval.master_id == master.id,
                BlockedInterval.booking_date == booking.booking_date,
                BlockedInterval.start_time < booking.end_time,
                BlockedInterval.end_time > booking.start_time,
            )
        )).scalars().first()
        if blocked:
            return False, f"На это время у вас установлен перерыв ({blocked.reason or 'перерыв'})", booking

        booking.master_id = master.id
        booking.master = master
        booking.status = "confirmed"
        booking.confirmed_at = datetime.now(timezone.utc)
        booking.assignment_deadline = None
        booking.client_reassign_deadline = None
        outbox_entry: Optional[NotificationOutbox] = None
        if enqueue_outbox:
            outbox_entry = _add_outbox_event(
                session,
                "booking_claimed",
                booking.id,
                {"claimer_telegram_id": master_telegram_id, "sync_cards": True},
            )
        try:
            await session.commit()
        except IntegrityError as e:
            await session.rollback()
            if _is_active_slot_integrity_error(e):
                return False, "У вас уже есть другая запись в это время", None
            logger.error(f"Неожиданная ошибка целостности базы данных при принятии записи #{booking_id}: {e}")
            raise
        await session.refresh(booking)
        setattr(booking, "_just_claimed", True)
        setattr(booking, "_outbox_id", outbox_entry.id if outbox_entry is not None else None)
        logger.info(f"Booking #{booking.id} claimed by master {master.full_name} (tg: {master_telegram_id})")
        return True, f"Вы успешно приняли заказ #{booking.id}!", booking


async def decline_booking_by_master(
    session: AsyncSession,
    booking_id: int,
    master_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
) -> tuple[bool, str, Optional[Booking]]:
    async with booking_lock:
        master = (await session.execute(
            select(Master).where(
                Master.telegram_id == master_telegram_id,
                Master.archived_at.is_(None),
            )
        )).scalar_one_or_none()
        if not master:
            return False, "Вы не зарегистрированы как мастер студии", None

        booking = (await session.execute(
            select(Booking)
            .options(
                selectinload(Booking.client_user),
                selectinload(Booking.master),
                selectinload(Booking.service),
            )
            .where(Booking.id == booking_id)
        )).scalar_one_or_none()
        if not booking:
            return False, "Запись не найдена", None

        if booking.status not in ("pending", "confirmed"):
            return False, f"Нельзя отклонить заказ в статусе '{booking.status}'", booking

        master_name = master.full_name
        if booking.master_id != master.id:
            if booking.is_any_master:
                # Мастер не назначен персонально, но получил броадкаст и отказывается от заявки
                cur_declined = _parse_declined_master_ids(booking.declined_master_ids)
                if master.id not in cur_declined:
                    cur_declined.append(master.id)
                booking.declined_master_ids = ",".join(str(x) for x in cur_declined)
                outbox_entry = (
                    _add_outbox_event(
                        session,
                        "booking_declined",
                        booking.id,
                        {"flow_status": "declined_broadcast", "master_name": master_name, "sync_cards": True},
                    )
                    if enqueue_outbox
                    else None
                )
                await session.commit()
                await session.refresh(booking)
                setattr(booking, "_outbox_id", outbox_entry.id if outbox_entry is not None else None)
                return True, "declined_broadcast", booking
            return False, "Вы не являетесь назначенным мастером этой записи", booking

        # Append master.id to declined list
        cur_declined = _parse_declined_master_ids(booking.declined_master_ids)
        if master.id not in cur_declined:
            cur_declined.append(master.id)
        booking.declined_master_ids = ",".join(str(x) for x in cur_declined)
        booking.confirmed_at = None

        if booking.is_any_master:
            # "Любой мастер": return back to search among other free masters
            other_free = await get_free_active_masters(
                session,
                booking.booking_date,
                booking.start_time,
                booking.end_time,
                exclude_ids=cur_declined,
                exclude_booking_id=booking.id,
            )
            if other_free:
                booking.status = "pending"
                booking.assignment_deadline = calculate_assignment_deadline(
                    booking.booking_date, booking.start_time
                )
                booking.master_id = other_free[0].id
                booking.master = other_free[0]
                outbox_entry = (
                    _add_outbox_event(
                        session,
                        "booking_declined",
                        booking.id,
                        {"flow_status": "declined_any", "master_name": master_name, "sync_cards": True},
                    )
                    if enqueue_outbox
                    else None
                )
                await session.commit()
                await session.refresh(booking)
                setattr(booking, "_outbox_id", outbox_entry.id if outbox_entry is not None else None)
                logger.info(f"Master {master_name} declined booking #{booking.id} (any_master). Status: pending.")
                return True, "declined_any", booking
            else:
                booking.status = "cancelled_by_admin"
                booking.assignment_deadline = None
                outbox_entry = (
                    _add_outbox_event(
                        session,
                        "booking_declined",
                        booking.id,
                        {"flow_status": "all_declined", "master_name": master_name, "sync_cards": True},
                    )
                    if enqueue_outbox
                    else None
                )
                await session.commit()
                await session.refresh(booking)
                setattr(booking, "_outbox_id", outbox_entry.id if outbox_entry is not None else None)
                logger.info(f"Master {master_name} declined booking #{booking.id} (any_master). No other free masters left. Status: cancelled_by_admin.")
                return True, "all_declined", booking
        else:
            # Specific master chosen by client: give client 10 minutes to choose another or auto-reassign
            booking.status = "awaiting_client_choice"
            booking.client_reassign_deadline = get_salon_now() + timedelta(minutes=10)
            outbox_entry = (
                _add_outbox_event(
                    session,
                    "booking_declined",
                    booking.id,
                    {"flow_status": "declined_specific", "master_name": master_name, "sync_cards": True},
                )
                if enqueue_outbox
                else None
            )
            await session.commit()
            await session.refresh(booking)
            setattr(booking, "_outbox_id", outbox_entry.id if outbox_entry is not None else None)
            logger.info(f"Master {master_name} declined specific booking #{booking.id}. Status: awaiting_client_choice.")
            return True, "declined_specific", booking


async def client_accept_any_master(
    session: AsyncSession,
    booking_id: int,
    client_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
) -> tuple[bool, str, Optional[Booking]]:
    async with booking_lock:
        booking = (await session.execute(
            select(Booking)
            .options(
                selectinload(Booking.client_user),
                selectinload(Booking.master),
                selectinload(Booking.service),
            )
            .where(Booking.id == booking_id)
        )).scalar_one_or_none()
        if not booking:
            return False, "Запись не найдена", None

        if not booking.client_user or booking.client_user.telegram_id != client_telegram_id:
            return False, "Действие доступно только клиенту данной записи", None

        if booking.status != "awaiting_client_choice":
            return False, f"Нельзя перевести запись в поиск мастера из статуса '{booking.status}'", booking

        cur_declined = _parse_declined_master_ids(booking.declined_master_ids)
        other_free = await get_free_active_masters(
            session,
            booking.booking_date,
            booking.start_time,
            booking.end_time,
            exclude_ids=cur_declined,
            exclude_booking_id=booking.id,
        )
        if not other_free:
            return False, "На выбранное время нет других свободных мастеров. Пожалуйста, выберите другое время или отмените запись.", booking

        booking.is_any_master = True
        booking.status = "pending"
        booking.client_reassign_deadline = None
        booking.assignment_deadline = calculate_assignment_deadline(booking.booking_date, booking.start_time)
        booking.master_id = other_free[0].id
        booking.master = other_free[0]

        outbox_entry = (
            _add_outbox_event(
                session,
                "client_accepted_any_master",
                booking.id,
                {"exclude_ids": cur_declined, "sync_cards": True},
            )
            if enqueue_outbox
            else None
        )
        await session.commit()
        await session.refresh(booking)
        setattr(booking, "_outbox_id", outbox_entry.id if outbox_entry is not None else None)
        logger.info(f"Client {client_telegram_id} accepted any master for booking #{booking.id}. Status: pending.")
        return True, "Поиск свободного мастера запущен!", booking


async def admin_reassign_booking(
    session: AsyncSession,
    booking_id: int,
    new_master_id: int,
    admin_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
) -> Booking:
    if not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Действие разрешено только администраторам")

    async with booking_lock:
        booking = (await session.execute(
            select(Booking)
            .options(
                selectinload(Booking.client_user),
                selectinload(Booking.master),
                selectinload(Booking.service),
            )
            .where(Booking.id == booking_id)
        )).scalar_one_or_none()
        if not booking:
            raise EntityNotFoundError("Запись не найдена")

        if booking.status not in ("pending", "confirmed", "awaiting_client_choice"):
            raise ValueError(f"Невозможно переназначить запись в статусе '{booking.status}'")

        master = (await session.execute(
            select(Master).where(
                Master.id == new_master_id,
                Master.is_active.is_(True),
                Master.archived_at.is_(None),
            )
        )).scalar_one_or_none()
        if not master:
            raise EntityNotFoundError("Мастер не найден")

        # Check if new master has conflicting active bookings
        conflict_stmt = select(Booking).where(
            Booking.id != booking.id,
            Booking.master_id == master.id,
            Booking.booking_date == booking.booking_date,
            Booking.status.in_(ACTIVE_BOOKING_STATUSES),
            Booking.start_time < booking.end_time,
            Booking.end_time > booking.start_time,
        )
        existing_conflict = (await session.execute(conflict_stmt)).scalars().first()
        if existing_conflict is not None:
            raise BookingConflictError(
                f"Мастер {master.full_name} уже занят в это время (запись #{existing_conflict.id})"
            )

        # Check if new master has conflicting blocked intervals
        block_stmt = select(BlockedInterval).where(
            BlockedInterval.master_id == master.id,
            BlockedInterval.booking_date == booking.booking_date,
            BlockedInterval.start_time < booking.end_time,
            BlockedInterval.end_time > booking.start_time,
        )
        existing_block = (await session.execute(block_stmt)).scalars().first()
        if existing_block is not None:
            raise BookingConflictError(
                f"Мастер {master.full_name} имеет перерыв в это время ({existing_block.reason or 'перерыв'})"
            )

        master_name = master.full_name
        booking.master_id = master.id
        booking.master = master
        booking.status = "confirmed"
        booking.confirmed_at = datetime.now(timezone.utc)
        booking.client_reassign_deadline = None
        booking.assignment_deadline = None

        outbox_entry: Optional[NotificationOutbox] = None
        try:
            if enqueue_outbox:
                outbox_entry = _add_outbox_event(session, "booking_reassigned", booking.id, {"sync_cards": True})
            await session.commit()
        except IntegrityError as e:
            await session.rollback()
            if _is_active_slot_integrity_error(e):
                raise BookingConflictError(f"Мастер {master_name} уже занят в это время") from e
            logger.error(f"Неожиданная ошибка целостности базы данных при переназначении записи #{booking_id}: {e}")
            raise
        await session.refresh(booking)
        setattr(booking, "_outbox_id", outbox_entry.id if outbox_entry is not None else None)
        logger.info(f"Booking #{booking.id} manually reassigned to master {master.full_name} by admin {admin_telegram_id}")
        return booking


async def _process_expired_awaiting_booking(
    session: AsyncSession,
    booking: Booking,
    *,
    now_m: datetime,
    has_bot: bool,
) -> Tuple[bool, Optional[Tuple[str, Dict[str, Any]]]]:
    booking_id = booking.id
    try:
        visit_started = datetime.combine(booking.booking_date, booking.start_time) <= now_m
        cur_declined = _parse_declined_master_ids(booking.declined_master_ids)
        other_free = (
            []
            if visit_started
            else await get_free_active_masters(
                session,
                booking.booking_date,
                booking.start_time,
                booking.end_time,
                exclude_ids=cur_declined,
                exclude_booking_id=booking.id,
            )
        )
        if other_free:
            booking.is_any_master = True
            booking.status = "pending"
            booking.client_reassign_deadline = None
            booking.assignment_deadline = calculate_assignment_deadline(
                booking.booking_date, booking.start_time
            )
            booking.master_id = other_free[0].id
            booking.master = other_free[0]
            outbox_entry = _add_outbox_event(
                session,
                "booking_awaiting_broadcast",
                booking.id,
                {"exclude_ids": cur_declined, "sync_cards": True},
            )
            await session.commit()
            await session.refresh(booking)
            logger.info(f"Booking #{booking.id} client reassign deadline expired -> switched to pending broadcast")
            if has_bot:
                return (
                    True,
                    (
                        "booking_awaiting_broadcast",
                        {
                            "booking_id": booking.id,
                            "outbox_id": outbox_entry.id,
                            "other_free": list(other_free),
                            "exclude_ids": cur_declined,
                        },
                    ),
                )
            return True, None

        booking.status = "cancelled_by_admin"
        booking.client_reassign_deadline = None
        booking.assignment_deadline = None
        outbox_entry = _add_outbox_event(
            session,
            "booking_expired_cancelled",
            booking.id,
            {"sync_cards": True},
        )
        await session.commit()
        await session.refresh(booking)
        logger.warning(
            f"Booking #{booking.id} client reassign deadline expired "
            f"({'visit already started' if visit_started else 'with no free masters'}). Status: cancelled_by_admin."
        )
        if has_bot:
            return (
                True,
                (
                    "booking_expired_cancelled",
                    {
                        "booking_id": booking.id,
                        "outbox_id": outbox_entry.id,
                    },
                ),
            )
        return True, None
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
) -> Tuple[bool, Optional[Tuple[str, Dict[str, Any]]]]:
    booking_id = booking.id
    try:
        visit_started = datetime.combine(booking.booking_date, booking.start_time) <= now_m
        cur_declined = _parse_declined_master_ids(booking.declined_master_ids)
        other_free = (
            []
            if (visit_started or not auto_assign_enabled)
            else await get_free_active_masters(
                session,
                booking.booking_date,
                booking.start_time,
                booking.end_time,
                exclude_ids=cur_declined,
                exclude_booking_id=booking.id,
            )
        )

        if not visit_started and auto_assign_enabled and other_free:
            best_master = other_free[0]
            booking.master_id = best_master.id
            booking.master = best_master
            booking.status = "confirmed"
            booking.confirmed_at = datetime.now(timezone.utc)
            booking.assignment_deadline = None
            client_tg_id = booking.client_user.telegram_id if booking.client_user else None
            outbox_entry = _add_outbox_event(
                session,
                "booking_auto_assigned",
                booking.id,
                {
                    "client_telegram_id": client_tg_id,
                    "master_id": best_master.id,
                    "master_name": best_master.full_name,
                    "sync_cards": True,
                },
            )
            await session.commit()
            await session.refresh(booking, attribute_names=["master_id", "status", "confirmed_at", "assignment_deadline"])
            logger.info(f"Booking #{booking.id} auto-assigned to master {best_master.full_name} upon timeout")
            if has_bot:
                return (
                    True,
                    (
                        "booking_auto_assigned",
                        {
                            "booking_id": booking.id,
                            "outbox_id": outbox_entry.id,
                            "best_master": best_master,
                            "client_telegram_id": client_tg_id,
                        },
                    ),
                )
            return True, None

        booking.status = "cancelled_by_admin"
        booking.assignment_deadline = None
        outbox_entry = _add_outbox_event(
            session,
            "booking_expired_cancelled",
            booking.id,
            {"sync_cards": True},
        )
        await session.commit()
        await session.refresh(booking, attribute_names=["status", "assignment_deadline"])
        logger.warning(
            f"Booking #{booking.id} expired "
            f"({'after visit start' if visit_started else 'without auto-assignment'}). Cancelled and alerting owners."
        )
        if has_bot:
            return (
                True,
                (
                    "booking_expired_cancelled",
                    {
                        "booking_id": booking.id,
                        "outbox_id": outbox_entry.id,
                    },
                ),
            )
        return True, None
    except SQLAlchemyError as db_err:
        await session.rollback()
        logger.error(f"Failed to process expired pending booking #{booking_id}: {db_err}", exc_info=True)
        return False, None


async def process_expired_bookings(session: AsyncSession, bot: Any) -> int:
    now_m = get_salon_now()
    processed_count = 0
    notifications_to_send: List[Tuple[str, Dict[str, Any]]] = []
    has_bot = bool(bot)

    async with booking_lock:
        # 1. Process awaiting_client_choice where deadline expired -> broadcast to other free masters
        awaiting_ids = list(
            (
                await session.execute(
                    select(Booking.id).where(
                        Booking.status == "awaiting_client_choice",
                        Booking.client_reassign_deadline.is_not(None),
                        Booking.client_reassign_deadline <= now_m,
                    )
                )
            ).scalars().all()
        )
        for booking_id in awaiting_ids:
            b = await get_booking_with_relations(session, booking_id)
            if b is None or b.status != "awaiting_client_choice":
                continue
            changed, notif = await _process_expired_awaiting_booking(
                session, b, now_m=now_m, has_bot=has_bot
            )
            if changed:
                processed_count += 1
            if notif is not None:
                notifications_to_send.append(notif)

        # 2. Process pending bookings where assignment_deadline expired
        pending_ids = list(
            (
                await session.execute(
                    select(Booking.id).where(
                        Booking.status == "pending",
                        Booking.assignment_deadline.is_not(None),
                        Booking.assignment_deadline <= now_m,
                    )
                )
            ).scalars().all()
        )
        auto_assign_enabled = bool(settings.salon.get("auto_assign_on_timeout", True))
        for booking_id in pending_ids:
            b = await get_booking_with_relations(session, booking_id)
            if b is None or b.status != "pending":
                continue
            changed, notif = await _process_expired_pending_booking(
                session,
                b,
                now_m=now_m,
                auto_assign_enabled=auto_assign_enabled,
                has_bot=has_bot,
            )
            if changed:
                processed_count += 1
            if notif is not None:
                notifications_to_send.append(notif)

    # Network I/O is performed completely outside booking_lock to prevent blocking concurrent bookings
    if bot and notifications_to_send:
        from notifiers.booking_notifier import dispatch_expired_booking_notifications
        await dispatch_expired_booking_notifications(session, bot, notifications_to_send)

    return processed_count

