from datetime import date, datetime, time, timedelta
from typing import Optional, Tuple

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.booking_lock import booking_lock
from core.booking_service import (
    BookingMutationResult,
    MasterActionResult,
    _add_outbox_event,
    _current_salon_tz_name,
    _ensure_client_has_no_overlap,
    _ensure_master_interval_free,
    _ensure_service_offer_matches,
    _format_utc_iso,
    _get_or_update_client_user,
    _is_active_slot_integrity_error,
    _is_client_overlap_integrity_error,
    _is_deadline_expired,
    _next_confirmed_at,
    _parse_declined_master_ids,
    _resolve_booking_master,
    _validate_booking_time_window,
    calculate_assignment_deadline,
)
from core.config import get_salon_now, settings
from core.exceptions import BookingConflictError, DomainPermissionError, EntityNotFoundError
from core.logger import setup_logger
from core.models import (
    ACTIVE_BOOKING_STATUSES,
    BlockedInterval,
    Booking,
    Master,
    NotificationOutbox,
    Service,
    build_booking_version_token,
    to_money,
)
from core.schedule_service import get_free_active_masters
from core.security import normalize_phone
from core.slot_service import resolve_booking_interval_end

logger = setup_logger("booking_assignment_service")


def get_master_decline_block_reason(
    booking: Booking,
    *,
    now_salon: Optional[datetime] = None,
) -> Optional[str]:
    """Return a Russian reason when a master can no longer decline a booking, else None."""
    if booking.status not in ("pending", "confirmed"):
        return f"Нельзя отклонить заказ в статусе '{booking.status}'"
    current = now_salon or get_salon_now()
    if booking.status == "pending":
        if datetime.combine(booking.booking_date, booking.start_time) <= current:
            return "Нельзя отклонить просроченную заявку после времени её начала"
    elif datetime.combine(booking.booking_date, booking.end_time) <= current:
        return "Нельзя отказаться от визита после времени его окончания"
    elif datetime.combine(booking.booking_date, booking.start_time) <= current:
        return "Нельзя самостоятельно отказаться от уже начавшегося визита. Свяжитесь с администратором для переназначения."
    return None


def is_booking_declinable_now(
    booking: Booking,
    *,
    now_salon: Optional[datetime] = None,
) -> bool:
    """Return True when the booking may still be declined by a master."""
    return get_master_decline_block_reason(booking, now_salon=now_salon) is None


async def _find_master_slot_conflict(
    session: AsyncSession,
    master_id: int,
    booking: Booking,
) -> Tuple[Optional[Booking], Optional[BlockedInterval]]:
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


async def claim_booking_by_master(
    session: AsyncSession,
    booking_id: int,
    master_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
) -> MasterActionResult:
    async with booking_lock:
        master = (
            await session.execute(
                select(Master).where(
                    Master.telegram_id == master_telegram_id,
                    Master.is_active.is_(True),
                    Master.archived_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if not master:
            return MasterActionResult(ok=False, message="Вы не зарегистрированы как мастер студии")

        booking = (
            await session.execute(
                select(Booking)
                .options(
                    selectinload(Booking.client_user),
                    selectinload(Booking.master),
                    selectinload(Booking.service),
                )
                .where(Booking.id == booking_id)
            )
        ).scalar_one_or_none()
        if not booking:
            return MasterActionResult(ok=False, message="Запись не найдена", stale_card=True)

        if booking.status == "confirmed":
            if booking.master_id == master.id:
                return MasterActionResult(
                    ok=True,
                    message="Вы уже приняли эту запись",
                    booking=booking,
                    changed=False,
                )
            other_name = booking.master.full_name if booking.master else "другим мастером"
            return MasterActionResult(
                ok=False,
                message=f"Заказ уже принят мастером {other_name}",
                booking=booking,
                stale_card=True,
            )

        if booking.status != "pending":
            return MasterActionResult(
                ok=False,
                message=f"Невозможно принять заказ в статусе '{booking.status}'",
                booking=booking,
                stale_card=True,
            )

        if _is_deadline_expired(
            booking.client_reassign_deadline, booking.deadline_tz, now_salon=get_salon_now()
        ):
            return MasterActionResult(
                ok=False,
                message="Время на выбор другого мастера истекло.",
                booking=booking,
                stale_card=True,
            )

        if datetime.combine(booking.booking_date, booking.start_time) <= get_salon_now():
            return MasterActionResult(
                ok=False,
                message="Нельзя принять просроченную заявку после времени её начала",
                booking=booking,
                stale_card=True,
            )

        if not booking.is_any_master and booking.master_id != master.id:
            return MasterActionResult(
                ok=False,
                message="Заказ оформлен к конкретному мастеру",
                booking=booking,
                stale_card=True,
            )

        if master.id in _parse_declined_master_ids(booking.declined_master_ids):
            return MasterActionResult(
                ok=False,
                message="Вы ранее отказались от этой заявки",
                booking=booking,
                stale_card=True,
            )

        conflict, blocked = await _find_master_slot_conflict(session, master.id, booking)
        if conflict is not None:
            return MasterActionResult(
                ok=False,
                message="У вас уже есть другая запись в это время",
                booking=booking,
            )
        if blocked is not None:
            return MasterActionResult(
                ok=False,
                message=f"На это время у вас установлен перерыв ({blocked.reason or 'перерыв'})",
                booking=booking,
            )

        confirmed_at = _next_confirmed_at(booking.confirmed_at)
        booking.master_id = master.id
        booking.master = master
        booking.status = "confirmed"
        booking.confirmed_at = confirmed_at
        booking.assignment_deadline = None
        booking.client_reassign_deadline = None
        booking.deadline_tz = None
        outbox_entry: Optional[NotificationOutbox] = None
        if enqueue_outbox:
            outbox_entry = _add_outbox_event(
                session,
                "booking_claimed",
                booking.id,
                {
                    "claimer_telegram_id": master_telegram_id,
                    "master_id": master.id,
                    "confirmed_at": _format_utc_iso(confirmed_at),
                    "sync_cards": True,
                },
            )
        try:
            await session.commit()
        except IntegrityError as e:
            await session.rollback()
            if _is_active_slot_integrity_error(e):
                return MasterActionResult(
                    ok=False,
                    message="У вас уже есть другая запись в это время",
                    booking=None,
                )
            logger.error(f"Неожиданная ошибка целостности БД при принятии записи #{booking_id} ({type(e).__name__})")
            raise
        await session.refresh(booking)
        logger.info(f"Booking #{booking.id} claimed by master {master.full_name} (tg: {master_telegram_id})")
        return MasterActionResult(
            ok=True,
            message=f"Вы успешно приняли заказ #{booking.id}!",
            booking=booking,
            outbox_id=outbox_entry.id if outbox_entry is not None else None,
            changed=True,
        )


async def _decline_broadcast_master(
    session: AsyncSession,
    booking: Booking,
    master_id: int,
    master_name: str,
    enqueue_outbox: bool,
) -> MasterActionResult:
    cur_declined = _parse_declined_master_ids(booking.declined_master_ids)
    if master_id in cur_declined:
        return MasterActionResult(
            ok=True,
            message="already_declined",
            booking=booking,
            outbox_id=None,
            changed=False,
        )
    cur_declined.append(master_id)
    booking.declined_master_ids = ",".join(str(x) for x in cur_declined)
    outbox_entry = (
        _add_outbox_event(
            session,
            "booking_declined",
            booking.id,
            {
                "flow_status": "declined_broadcast",
                "master_name": master_name,
                "booking_date": booking.booking_date.isoformat(),
                "start_time": booking.start_time.strftime("%H:%M"),
                "sync_cards": True,
            },
        )
        if enqueue_outbox
        else None
    )
    await session.commit()
    await session.refresh(booking)
    return MasterActionResult(
        ok=True,
        message="declined_broadcast",
        booking=booking,
        outbox_id=outbox_entry.id if outbox_entry is not None else None,
        changed=True,
    )


async def _decline_assigned_any_master(
    session: AsyncSession,
    booking: Booking,
    cur_declined: list[int],
    master_name: str,
    enqueue_outbox: bool,
) -> MasterActionResult:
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
        booking.deadline_tz = _current_salon_tz_name()
        booking.master_id = other_free[0].id
        booking.master = other_free[0]
        flow_status = "declined_any"
        logger.info(f"Master {master_name} declined booking #{booking.id} (any_master). Status: pending.")
    else:
        booking.status = "cancelled_by_admin"
        booking.assignment_deadline = None
        booking.deadline_tz = None
        flow_status = "all_declined"
        logger.info(
            f"Master {master_name} declined booking #{booking.id} (any_master). "
            "No other free masters left. Status: cancelled_by_admin."
        )

    outbox_entry = (
        _add_outbox_event(
            session,
            "booking_declined",
            booking.id,
            {
                "flow_status": flow_status,
                "master_name": master_name,
                "booking_date": booking.booking_date.isoformat(),
                "start_time": booking.start_time.strftime("%H:%M"),
                "assignment_deadline": (
                    _format_utc_iso(booking.assignment_deadline)
                    if booking.assignment_deadline is not None
                    else None
                ),
                "sync_cards": True,
            },
        )
        if enqueue_outbox
        else None
    )
    await session.commit()
    await session.refresh(booking)
    return MasterActionResult(
        ok=True,
        message=flow_status,
        booking=booking,
        outbox_id=outbox_entry.id if outbox_entry is not None else None,
        changed=True,
    )


async def _decline_specific_master(
    session: AsyncSession,
    booking: Booking,
    master_name: str,
    enqueue_outbox: bool,
) -> MasterActionResult:
    # Give client 10 minutes to choose another option or wait for auto-broadcast
    booking.status = "awaiting_client_choice"
    booking.client_reassign_deadline = get_salon_now() + timedelta(minutes=10)
    booking.deadline_tz = _current_salon_tz_name()
    outbox_entry = (
        _add_outbox_event(
            session,
            "booking_declined",
            booking.id,
            {
                "flow_status": "declined_specific",
                "master_name": master_name,
                "booking_date": booking.booking_date.isoformat(),
                "start_time": booking.start_time.strftime("%H:%M"),
                "declined_master_ids": booking.declined_master_ids or "",
                "client_reassign_deadline": _format_utc_iso(booking.client_reassign_deadline),
                "sync_cards": True,
            },
        )
        if enqueue_outbox
        else None
    )
    await session.commit()
    await session.refresh(booking)
    logger.info(f"Master {master_name} declined specific booking #{booking.id}. Status: awaiting_client_choice.")
    return MasterActionResult(
        ok=True,
        message="declined_specific",
        booking=booking,
        outbox_id=outbox_entry.id if outbox_entry is not None else None,
        changed=True,
    )


async def decline_booking_by_master(
    session: AsyncSession,
    booking_id: int,
    master_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
    expected_version: Optional[str] = None,
) -> MasterActionResult:
    async with booking_lock:
        master = (
            await session.execute(
                select(Master).where(
                    Master.telegram_id == master_telegram_id,
                    Master.archived_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if not master:
            return MasterActionResult(ok=False, message="Вы не зарегистрированы как мастер студии")

        booking = (
            await session.execute(
                select(Booking)
                .options(
                    selectinload(Booking.client_user),
                    selectinload(Booking.master),
                    selectinload(Booking.service),
                )
                .where(Booking.id == booking_id)
            )
        ).scalar_one_or_none()
        if not booking:
            return MasterActionResult(ok=False, message="Запись не найдена", stale_card=True)

        if expected_version is not None and build_booking_version_token(booking) != expected_version:
            return MasterActionResult(
                ok=False,
                message="Параметры заказа изменились (например, визит был перенесён). Откройте актуальную карточку.",
                booking=booking,
                stale_card=True,
            )

        block_reason = get_master_decline_block_reason(booking)
        if block_reason is not None:
            return MasterActionResult(
                ok=False,
                message=block_reason,
                booking=booking,
                stale_card=True,
            )

        master_name = master.full_name
        if booking.master_id != master.id:
            if booking.is_any_master:
                if booking.status == "confirmed":
                    other_name = booking.master.full_name if booking.master else "другим мастером"
                    return MasterActionResult(
                        ok=False,
                        message=f"Заказ уже принят мастером {other_name}",
                        booking=booking,
                        stale_card=True,
                    )
                return await _decline_broadcast_master(
                    session, booking, master.id, master_name, enqueue_outbox
                )
            return MasterActionResult(
                ok=False,
                message="Вы не являетесь назначенным мастером этой записи",
                booking=booking,
                stale_card=True,
            )

        cur_declined = _parse_declined_master_ids(booking.declined_master_ids)
        if master.id not in cur_declined:
            cur_declined.append(master.id)
        booking.declined_master_ids = ",".join(str(x) for x in cur_declined)
        booking.confirmed_at = None

        if booking.is_any_master:
            return await _decline_assigned_any_master(
                session, booking, cur_declined, master_name, enqueue_outbox
            )
        return await _decline_specific_master(session, booking, master_name, enqueue_outbox)


async def client_accept_any_master(
    session: AsyncSession,
    booking_id: int,
    client_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
) -> MasterActionResult:
    async with booking_lock:
        booking = (
            await session.execute(
                select(Booking)
                .options(
                    selectinload(Booking.client_user),
                    selectinload(Booking.master),
                    selectinload(Booking.service),
                )
                .where(Booking.id == booking_id)
            )
        ).scalar_one_or_none()
        if not booking:
            return MasterActionResult(ok=False, message="Запись не найдена")

        if not booking.client_user or booking.client_user.telegram_id != client_telegram_id:
            return MasterActionResult(
                ok=False,
                message="Действие доступно только клиенту данной записи",
            )

        if booking.status != "awaiting_client_choice":
            return MasterActionResult(
                ok=False,
                message=f"Нельзя перевести запись в поиск мастера из статуса '{booking.status}'",
                booking=booking,
            )

        if _is_deadline_expired(
            booking.client_reassign_deadline, booking.deadline_tz, now_salon=get_salon_now()
        ):
            return MasterActionResult(
                ok=False,
                message="Время на выбор другого мастера истекло.",
                booking=booking,
                stale_card=True,
            )

        if datetime.combine(booking.booking_date, booking.start_time) <= get_salon_now():
            return MasterActionResult(
                ok=False,
                message="Время визита уже наступило или прошло. Пожалуйста, оформите новую запись.",
                booking=booking,
            )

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
            return MasterActionResult(
                ok=False,
                message=(
                    "На выбранное время нет других свободных мастеров. "
                    "Пожалуйста, выберите другое время или отмените запись."
                ),
                booking=booking,
            )

        booking.is_any_master = True
        booking.status = "pending"
        booking.client_reassign_deadline = None
        booking.assignment_deadline = calculate_assignment_deadline(booking.booking_date, booking.start_time)
        booking.deadline_tz = _current_salon_tz_name()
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
        logger.info(f"Client {client_telegram_id} accepted any master for booking #{booking.id}. Status: pending.")
        return MasterActionResult(
            ok=True,
            message="Поиск свободного мастера запущен!",
            booking=booking,
            outbox_id=outbox_entry.id if outbox_entry is not None else None,
            changed=True,
        )


async def admin_reassign_booking(
    session: AsyncSession,
    booking_id: int,
    new_master_id: int,
    admin_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
) -> BookingMutationResult:
    if not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Действие разрешено только администраторам")

    async with booking_lock:
        booking = (
            await session.execute(
                select(Booking)
                .options(
                    selectinload(Booking.client_user),
                    selectinload(Booking.master),
                    selectinload(Booking.service),
                )
                .where(Booking.id == booking_id)
            )
        ).scalar_one_or_none()
        if not booking:
            raise EntityNotFoundError("Запись не найдена")

        if booking.status not in ("pending", "confirmed", "awaiting_client_choice"):
            raise ValueError(f"Невозможно переназначить запись в статусе '{booking.status}'")

        now_salon = get_salon_now()
        if booking.status in ("pending", "awaiting_client_choice"):
            if datetime.combine(booking.booking_date, booking.start_time) <= now_salon:
                raise ValueError("Нельзя подтвердить и переназначить просроченную заявку после времени её начала")
        elif datetime.combine(booking.booking_date, booking.end_time) <= now_salon:
            raise ValueError("Нельзя переназначить визит после времени его окончания")

        master = (
            await session.execute(
                select(Master).where(
                    Master.id == new_master_id,
                    Master.is_active.is_(True),
                    Master.archived_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if not master:
            raise EntityNotFoundError("Мастер не найден")

        existing_conflict, existing_block = await _find_master_slot_conflict(session, master.id, booking)
        if existing_conflict is not None:
            raise BookingConflictError(
                f"Мастер {master.full_name} уже занят в это время (запись #{existing_conflict.id})"
            )
        if existing_block is not None:
            raise BookingConflictError(
                f"Мастер {master.full_name} имеет перерыв в это время ({existing_block.reason or 'перерыв'})"
            )

        master_name = master.full_name
        confirmed_at = _next_confirmed_at(booking.confirmed_at)
        booking.master_id = master.id
        booking.master = master
        booking.status = "confirmed"
        booking.confirmed_at = confirmed_at
        booking.client_reassign_deadline = None
        booking.assignment_deadline = None
        booking.deadline_tz = None

        outbox_entry: Optional[NotificationOutbox] = None
        try:
            if enqueue_outbox:
                outbox_entry = _add_outbox_event(
                    session,
                    "booking_reassigned",
                    booking.id,
                    {
                        "master_id": master.id,
                        "confirmed_at": _format_utc_iso(confirmed_at),
                        "sync_cards": True,
                    },
                )
            await session.commit()
        except IntegrityError as e:
            await session.rollback()
            if _is_active_slot_integrity_error(e):
                raise BookingConflictError(f"Мастер {master_name} уже занят в это время") from e
            logger.error(f"Неожиданная ошибка целостности базы данных при переназначении записи #{booking_id}: {e}")
            raise
        await session.refresh(booking)
        logger.info(
            f"Booking #{booking.id} manually reassigned to master {master.full_name} by admin {admin_telegram_id}"
        )
        return BookingMutationResult(
            booking=booking,
            outbox_id=outbox_entry.id if outbox_entry is not None else None,
        )


async def client_reassign_booking(
    session: AsyncSession,
    booking_id: int,
    client_telegram_id: int,
    *,
    master_id: int,
    service_id: int,
    booking_date: date,
    start_time: time,
    client_name: str,
    client_phone: str,
    comment: Optional[str] = None,
    enqueue_outbox: bool = True,
    expected_price: Optional[float] = None,
    expected_duration_minutes: Optional[int] = None,
) -> BookingMutationResult:
    """Atomically replace a booking in awaiting_client_choice with a new master/time selection."""
    async with booking_lock:
        booking = (
            await session.execute(
                select(Booking)
                .options(
                    selectinload(Booking.client_user),
                    selectinload(Booking.master),
                    selectinload(Booking.service),
                )
                .where(Booking.id == booking_id)
            )
        ).scalar_one_or_none()
        if not booking:
            raise EntityNotFoundError("Запись не найдена")

        if not booking.client_user or booking.client_user.telegram_id != client_telegram_id:
            raise DomainPermissionError("Вы можете изменить только свою собственную запись")

        if booking.status != "awaiting_client_choice":
            raise ValueError("Запись больше не ожидает выбора другого мастера")

        now_salon = get_salon_now()
        if _is_deadline_expired(
            booking.client_reassign_deadline, booking.deadline_tz, now_salon=now_salon
        ):
            raise ValueError("Время на выбор другого мастера истекло")

        service = (
            await session.execute(
                select(Service).where(
                    Service.id == service_id,
                    Service.is_active.is_(True),
                    Service.archived_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if not service:
            raise EntityNotFoundError("Услуга не найдена или не активна")
        _ensure_service_offer_matches(service, expected_price, expected_duration_minutes)

        end_time = resolve_booking_interval_end(booking_date, start_time, service.duration_minutes)
        _validate_booking_time_window(
            booking_date, start_time, end_time, ignore_lead_time=False
        )

        same_slot = booking.booking_date == booking_date and booking.start_time == start_time
        declined_ids = _parse_declined_master_ids(booking.declined_master_ids) if same_slot else []
        if master_id and master_id in declined_ids:
            raise BookingConflictError(
                "Этот мастер уже отказался от заявки на выбранное время. Выберите другого мастера или другое время."
            )

        await _ensure_client_has_no_overlap(
            session,
            client_telegram_id,
            booking_date,
            start_time,
            end_time,
            exclude_booking_id=booking.id,
        )
        master, is_any_master = await _resolve_booking_master(
            session,
            master_id,
            service_id,
            booking_date,
            start_time,
            ignore_lead_time=False,
            exclude_master_ids=declined_ids,
            exclude_booking_id=booking.id,
        )
        await _ensure_master_interval_free(
            session,
            master,
            booking_date,
            start_time,
            end_time,
            exclude_booking_id=booking.id,
        )

        clean_name = client_name.strip() or "Гость"
        raw_phone = client_phone.strip()
        clean_phone = normalize_phone(raw_phone) or raw_phone
        clean_comment = comment.strip() if isinstance(comment, str) else None
        user = await _get_or_update_client_user(
            session, booking.client_user, client_telegram_id, clean_name, clean_phone
        )

        booking.client_user_id = user.id
        booking.service_id = service.id
        booking.service = service
        booking.master_id = master.id
        booking.master = master
        booking.is_any_master = is_any_master
        booking.booking_date = booking_date
        booking.start_time = start_time
        booking.end_time = end_time
        booking.price = to_money(service.price)
        booking.status = "pending"
        booking.confirmed_at = None
        booking.client_reassign_deadline = None
        booking.assignment_deadline = (
            calculate_assignment_deadline(booking_date, start_time) if is_any_master else None
        )
        booking.deadline_tz = _current_salon_tz_name() if is_any_master else None
        booking.declined_master_ids = (
            ",".join(str(x) for x in declined_ids) if declined_ids else None
        ) if same_slot else None
        booking.client_name = clean_name
        booking.client_phone = clean_phone
        booking.comment = clean_comment or None

        outbox_entry: Optional[NotificationOutbox] = None
        try:
            if enqueue_outbox:
                outbox_payload: dict[str, object] = {
                    "client_telegram_id": client_telegram_id,
                    "sync_cards": True,
                    "dedup_sent": True,
                }
                if declined_ids:
                    outbox_payload["exclude_ids"] = declined_ids
                outbox_entry = _add_outbox_event(
                    session,
                    "booking_created",
                    booking.id,
                    outbox_payload,
                )
            await session.commit()
        except IntegrityError as e:
            await session.rollback()
            if _is_client_overlap_integrity_error(e):
                raise BookingConflictError(
                    f"У вас уже есть активная запись на {start_time.strftime('%H:%M')} — "
                    f"{end_time.strftime('%H:%M')}"
                ) from e
            if _is_active_slot_integrity_error(e):
                raise BookingConflictError(
                    f"Выбранное время ({start_time.strftime('%H:%M')} — {end_time.strftime('%H:%M')}) "
                    "уже занято у выбранного мастера"
                ) from e
            logger.error(
                f"Неожиданная ошибка целостности БД при переоформлении записи #{booking_id} ({type(e).__name__})"
            )
            raise
        await session.refresh(booking)
        logger.info(
            f"Booking #{booking.id} updated by client {client_telegram_id}: "
            f"master={master.full_name}, slot={booking_date.isoformat()} {start_time.strftime('%H:%M')}"
        )
        return BookingMutationResult(
            booking=booking,
            outbox_id=outbox_entry.id if outbox_entry is not None else None,
            changed=True,
        )
