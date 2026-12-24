"""Booking reassignment workflows for clients and administrators."""

from __future__ import annotations

from datetime import date, datetime, time

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_deadlines import (
    calculate_assignment_deadline,
    format_utc_iso,
    is_deadline_expired,
    next_confirmed_at,
    parse_declined_master_ids,
)
from core.booking_guards import (
    add_outbox_event,
    ensure_client_has_no_overlap,
    ensure_master_interval_free,
    ensure_service_offer_matches,
    find_master_slot_conflict,
    get_or_update_client_user,
    load_active_service,
    normalize_client_contact,
    resolve_booking_master,
    validate_booking_time_window,
)
from core.booking_service import BookingMutationResult, BookingRequest, MasterActionResult
from core.config import get_salon_now, settings
from core.db_transactions import booking_record_write
from core.exceptions import (
    BookingConflictError,
    DomainError,
    DomainPermissionError,
    EntityNotFoundError,
)
from core.logger import setup_logger
from core.models import Booking, Master, NotificationOutbox, Service, User, to_money
from core.schedule_service import get_free_active_masters
from core.slot_service import resolve_booking_interval_end
from core.sqlite_errors import translate_booking_integrity_error

logger = setup_logger("booking_reassign_service")


def _validate_accept_any_master(
    booking: Booking | None,
    client_telegram_id: int,
    current: datetime,
) -> MasterActionResult | None:
    if not booking:
        return MasterActionResult(ok=False, message="Запись не найдена")
    if not booking.client_user or booking.client_user.telegram_id != client_telegram_id:
        return MasterActionResult(ok=False, message="Действие доступно только клиенту данной записи")
    if booking.status != "awaiting_client_choice":
        return MasterActionResult(
            ok=False,
            message=f"Нельзя перевести запись в поиск мастера из статуса '{booking.status}'",
            booking=booking,
        )
    if is_deadline_expired(booking.client_reassign_deadline, booking.deadline_tz, now_salon=current):
        return MasterActionResult(
            ok=False,
            message="Время на выбор другого мастера истекло.",
            booking=booking,
            stale_card=True,
        )
    if datetime.combine(booking.booking_date, booking.start_time) <= current:
        return MasterActionResult(
            ok=False,
            message="Время визита уже наступило или прошло. Пожалуйста, оформите новую запись.",
            booking=booking,
        )
    return None


async def client_accept_any_master(
    session: AsyncSession,
    booking_id: int,
    client_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
    now_salon: datetime | None = None,
) -> MasterActionResult:
    async with booking_record_write(session, booking_id) as booking:
        current = now_salon or get_salon_now()
        rejection = _validate_accept_any_master(booking, client_telegram_id, current)
        if rejection is not None or booking is None:
            return rejection or MasterActionResult(ok=False, message="Запись не найдена")

        cur_declined = parse_declined_master_ids(booking.declined_master_ids)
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
        booking.assignment_deadline, booking.deadline_tz = calculate_assignment_deadline(
            booking.booking_date, booking.start_time, now_salon=current
        )
        booking.master_id = other_free[0].id
        booking.master = other_free[0]

        outbox_entry = (
            add_outbox_event(
                session,
                "client_accepted_any_master",
                booking.id,
                {"exclude_ids": cur_declined, "sync_cards": True},
            )
            if enqueue_outbox
            else None
        )
        await session.commit()
        logger.info(f"Client {client_telegram_id} accepted any master for booking #{booking.id}. Status: pending.")
        return MasterActionResult(
            ok=True,
            message="Поиск свободного мастера запущен!",
            booking=booking,
            outbox_id=outbox_entry.id if outbox_entry is not None else None,
            changed=True,
        )


def _validate_admin_reassign_window(booking: Booking, current: datetime) -> None:
    if booking.status not in ("pending", "confirmed", "awaiting_client_choice"):
        raise DomainError(f"Невозможно переназначить запись в статусе '{booking.status}'")
    if booking.status in ("pending", "awaiting_client_choice"):
        if datetime.combine(booking.booking_date, booking.start_time) <= current:
            raise DomainError("Нельзя подтвердить и переназначить просроченную заявку после времени её начала")
    elif datetime.combine(booking.booking_date, booking.end_time) <= current:
        raise DomainError("Нельзя переназначить визит после времени его окончания")


async def _commit_admin_reassign(
    session: AsyncSession,
    booking: Booking,
    master_id: int,
    master_name: str,
    confirmed_at: datetime,
    *,
    enqueue_outbox: bool,
) -> NotificationOutbox | None:
    outbox_entry: NotificationOutbox | None = None
    try:
        if enqueue_outbox:
            outbox_entry = add_outbox_event(
                session,
                "booking_reassigned",
                booking.id,
                {"master_id": master_id, "confirmed_at": format_utc_iso(confirmed_at), "sync_cards": True},
            )
        await session.commit()
        return outbox_entry
    except IntegrityError as e:
        await session.rollback()
        conflict = translate_booking_integrity_error(
            e,
            slot_conflict_message=f"Мастер {master_name} уже занят в это время",
        )
        if conflict is not None:
            raise conflict from e
        logger.error(
            f"Unexpected DB integrity error while reassigning booking #{booking.id} ({type(e).__name__})"
        )
        raise


async def admin_reassign_booking(
    session: AsyncSession,
    booking_id: int,
    new_master_id: int,
    admin_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
    now_salon: datetime | None = None,
) -> BookingMutationResult:
    if not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Действие разрешено только администраторам")

    async with booking_record_write(session, booking_id) as booking:
        if not booking:
            raise EntityNotFoundError("Запись не найдена")
        _validate_admin_reassign_window(booking, now_salon or get_salon_now())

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

        existing_conflict, existing_block = await find_master_slot_conflict(session, master.id, booking)
        if existing_conflict is not None:
            raise BookingConflictError(
                f"Мастер {master.full_name} уже занят в это время (запись #{existing_conflict.id})"
            )
        if existing_block is not None:
            raise BookingConflictError(
                f"Мастер {master.full_name} имеет перерыв в это время ({existing_block.reason or 'перерыв'})"
            )

        master_name = master.full_name
        confirmed_at = next_confirmed_at(booking.confirmed_at)
        booking.master_id = master.id
        booking.master = master
        booking.status = "confirmed"
        booking.confirmed_at = confirmed_at
        booking.client_reassign_deadline = None
        booking.assignment_deadline = None
        booking.deadline_tz = None

        outbox_entry = await _commit_admin_reassign(
            session, booking, master.id, master_name, confirmed_at, enqueue_outbox=enqueue_outbox
        )
        logger.info(
            f"Booking #{booking.id} manually reassigned to master {master_name} by admin {admin_telegram_id}"
        )
        return BookingMutationResult(
            booking=booking,
            outbox_id=outbox_entry.id if outbox_entry is not None else None,
        )


def _validate_reassign_preconditions(
    booking: Booking | None,
    client_telegram_id: int,
    now_salon: datetime,
) -> Booking:
    if not booking:
        raise EntityNotFoundError("Запись не найдена")
    if not booking.client_user or booking.client_user.telegram_id != client_telegram_id:
        raise DomainPermissionError("Вы можете изменить только свою собственную запись")
    if booking.status != "awaiting_client_choice":
        raise DomainError("Запись больше не ожидает выбора другого мастера")
    if is_deadline_expired(booking.client_reassign_deadline, booking.deadline_tz, now_salon=now_salon):
        raise DomainError("Время на выбор другого мастера истекло")
    return booking


def _apply_client_reassign_fields(
    booking: Booking,
    *,
    user: User,
    service: Service,
    master: Master,
    is_any_master: bool,
    booking_date: date,
    start_time: time,
    end_time: time,
    same_slot: bool,
    declined_ids: list[int],
    clean_name: str,
    clean_phone: str,
    clean_comment: str | None,
    now_salon: datetime,
) -> None:
    """Mutate booking fields in place for a client reassignment request."""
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
    booking.assignment_deadline, booking.deadline_tz = (
        calculate_assignment_deadline(booking_date, start_time, now_salon=now_salon)
        if is_any_master
        else (None, None)
    )
    booking.declined_master_ids = (
        ",".join(str(x) for x in declined_ids) if declined_ids else None
    ) if same_slot else None
    booking.client_name = clean_name
    booking.client_phone = clean_phone
    booking.comment = clean_comment


def _enqueue_client_reassign_outbox(
    session: AsyncSession,
    booking_id: int,
    client_telegram_id: int,
    declined_ids: list[int],
    *,
    booking_date: date,
    start_time: time,
    master_id: int,
) -> NotificationOutbox:
    """Enqueue outbox notification for a client-reassigned booking."""
    outbox_payload: dict[str, object] = {
        "client_telegram_id": client_telegram_id,
        "booking_date": booking_date.isoformat(),
        "start_time": start_time.strftime("%H:%M"),
        "master_id": master_id,
        "sync_cards": True,
        "dedup_sent": True,
    }
    if declined_ids:
        outbox_payload["exclude_ids"] = declined_ids
    return add_outbox_event(session, "booking_created", booking_id, outbox_payload)


async def _commit_client_reassign(
    session: AsyncSession,
    booking_id: int,
    client_telegram_id: int,
    declined_ids: list[int],
    booking_date: date,
    start_time: time,
    end_time: time,
    master_id: int,
    *,
    enqueue_outbox: bool,
) -> NotificationOutbox | None:
    outbox_entry: NotificationOutbox | None = None
    try:
        if enqueue_outbox:
            outbox_entry = _enqueue_client_reassign_outbox(
                session,
                booking_id,
                client_telegram_id,
                declined_ids,
                booking_date=booking_date,
                start_time=start_time,
                master_id=master_id,
            )
        await session.commit()
        return outbox_entry
    except IntegrityError as e:
        await session.rollback()
        conflict = translate_booking_integrity_error(e, start_time=start_time, end_time=end_time)
        if conflict is not None:
            raise conflict from e
        logger.error(
            f"Unexpected DB integrity error while updating booking #{booking_id} ({type(e).__name__})"
        )
        raise


async def client_reassign_booking_from_request(
    session: AsyncSession,
    booking_id: int,
    request: BookingRequest,
    *,
    enqueue_outbox: bool = True,
    now_salon: datetime | None = None,
) -> BookingMutationResult:
    """Atomically replace a booking in awaiting_client_choice with a new master/time selection."""
    booking_date, start_time = request.booking_date, request.start_time
    client_telegram_id = request.client_telegram_id
    async with booking_record_write(session, booking_id, extra_dates=(booking_date,)) as raw_booking:
        current = now_salon or get_salon_now()
        booking = _validate_reassign_preconditions(raw_booking, client_telegram_id, current)

        service = await load_active_service(session, request.service_id)
        ensure_service_offer_matches(service, request.expected_price, request.expected_duration_minutes)
        end_time = resolve_booking_interval_end(booking_date, start_time, service.duration_minutes)
        validate_booking_time_window(
            booking_date, start_time, end_time, ignore_lead_time=False, now_salon=current
        )

        same_slot = booking.booking_date == booking_date and booking.start_time == start_time
        declined_ids = parse_declined_master_ids(booking.declined_master_ids) if same_slot else []
        if request.master_id and request.master_id in declined_ids:
            raise BookingConflictError(
                "Этот мастер уже отказался от заявки на выбранное время. Выберите другого мастера или другое время."
            )

        await ensure_client_has_no_overlap(
            session, client_telegram_id, booking_date, start_time, end_time, exclude_booking_id=booking.id
        )
        master, is_any_master = await resolve_booking_master(
            session,
            request.master_id,
            request.service_id,
            booking_date,
            start_time,
            end_time=end_time,
            ignore_lead_time=False,
            exclude_master_ids=declined_ids,
            exclude_booking_id=booking.id,
            now_salon=current,
        )
        await ensure_master_interval_free(
            session, master, booking_date, start_time, end_time, exclude_booking_id=booking.id
        )

        clean_name, clean_phone, clean_comment = normalize_client_contact(
            request.client_name, request.client_phone, request.comment
        )
        user = await get_or_update_client_user(
            session, booking.client_user, client_telegram_id, clean_name, clean_phone
        )
        _apply_client_reassign_fields(
            booking, user=user, service=service, master=master, is_any_master=is_any_master,
            booking_date=booking_date, start_time=start_time, end_time=end_time,
            same_slot=same_slot, declined_ids=declined_ids,
            clean_name=clean_name, clean_phone=clean_phone, clean_comment=clean_comment,
            now_salon=current,
        )
        outbox_entry = await _commit_client_reassign(
            session,
            booking.id,
            client_telegram_id,
            declined_ids,
            booking_date,
            start_time,
            end_time,
            master.id,
            enqueue_outbox=enqueue_outbox,
        )
        logger.info(
            f"Booking #{booking.id} updated by client {client_telegram_id}: "
            f"master={master.full_name}, slot={booking_date.isoformat()} {start_time.strftime('%H:%M')}"
        )
        return BookingMutationResult(
            booking=booking,
            outbox_id=outbox_entry.id if outbox_entry is not None else None,
            changed=True,
        )
