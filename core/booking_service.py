"""Core booking lifecycle operations: queries, creation, cancellation, confirmation, completion."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_deadlines import (
    calculate_assignment_deadline,
    format_utc_iso,
    is_deadline_expired,
    next_confirmed_at,
    rebase_active_deadlines_for_timezone,
)
from core.booking_guards import (
    add_outbox_event,
    build_booking_entity,
    enqueue_booking_creation_records,
    ensure_client_has_no_overlap,
    ensure_master_interval_free,
    ensure_service_offer_matches,
    find_idempotent_replay,
    get_booking_with_relations,
    get_or_update_client_user,
    is_active_slot_integrity_error,
    load_active_service,
    mask_phone,
    normalize_client_contact,
    resolve_booking_master,
    validate_booking_time_window,
)
from core.config import get_salon_now, settings
from core.db_transactions import (
    booking_record_write,
    date_lock_key,
    serializable_write,
)
from core.exceptions import BookingConflictError, DomainPermissionError, EntityNotFoundError
from core.logger import setup_logger
from core.models import (
    ACTIVE_BOOKING_STATUSES,
    Booking,
    NotificationOutbox,
    build_booking_version_token,
)
from core.slot_service import resolve_booking_interval_end
from core.sqlite_errors import sqlite_error_name, translate_booking_integrity_error

logger = setup_logger("booking_service")

# Compatibility aliases for existing test monkeypatches and imports.
_is_deadline_expired = is_deadline_expired
_is_active_slot_integrity_error = is_active_slot_integrity_error
_mask_phone = mask_phone
_ensure_client_has_no_overlap = ensure_client_has_no_overlap

__all__ = [
    "BookingMutationResult",
    "BookingOptions",
    "BookingRequest",
    "MasterActionResult",
    "calculate_assignment_deadline",
    "cancel_booking",
    "complete_booking",
    "confirm_booking",
    "create_booking",
    "create_booking_from_request",
    "get_booking_with_relations",
    "get_client_cancel_block_reason",
    "rebase_active_deadlines_for_timezone",
]


@dataclass(frozen=True, slots=True)
class BookingMutationResult:
    booking: Booking
    outbox_id: int | None = None
    changed: bool = True
    idempotent_replay: bool = False


@dataclass(frozen=True, slots=True)
class MasterActionResult:
    ok: bool
    message: str
    booking: Booking | None = None
    outbox_id: int | None = None
    changed: bool = False
    stale_card: bool = False


@dataclass(frozen=True, kw_only=True, slots=True)
class BookingRequest:
    client_telegram_id: int
    client_name: str
    client_phone: str
    master_id: int
    service_id: int
    booking_date: date
    start_time: time
    comment: str | None = None
    expected_price: float | None = None
    expected_duration_minutes: int | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class BookingOptions:
    ignore_lead_time: bool = False
    outbox_event_type: str | None = "booking_created"
    idempotency_key: str | None = None
    idempotency_hash: str | None = None
    auto_confirm: bool = False
    actor_admin_id: int | None = None


async def create_booking(
    session: AsyncSession,
    client_telegram_id: int,
    client_name: str,
    client_phone: str,
    master_id: int,
    service_id: int,
    booking_date: date,
    start_time: time,
    comment: str | None = None,
    ignore_lead_time: bool = False,
    outbox_event_type: str | None = "booking_created",
    idempotency_key: str | None = None,
    idempotency_hash: str | None = None,
    auto_confirm: bool = False,
    actor_admin_id: int | None = None,
    expected_price: float | None = None,
    expected_duration_minutes: int | None = None,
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
    """Validate availability, persist a new booking atomically, and enqueue side-effect records."""
    client_telegram_id = request.client_telegram_id
    booking_date, start_time = request.booking_date, request.start_time
    async with serializable_write(session, keys=(date_lock_key(booking_date),)):
        existing_idem, existing_booking = await find_idempotent_replay(
            session, client_telegram_id, options.idempotency_key, options.idempotency_hash
        )
        if existing_booking is not None:
            return BookingMutationResult(
                booking=existing_booking,
                outbox_id=None,
                changed=False,
                idempotent_replay=True,
            )

        service = await load_active_service(session, request.service_id)
        ensure_service_offer_matches(service, request.expected_price, request.expected_duration_minutes)

        now_salon = get_salon_now()
        end_time = resolve_booking_interval_end(booking_date, start_time, service.duration_minutes)
        validate_booking_time_window(
            booking_date,
            start_time,
            end_time,
            ignore_lead_time=options.ignore_lead_time,
            now_salon=now_salon,
        )
        user = await _ensure_client_has_no_overlap(
            session, client_telegram_id, booking_date, start_time, end_time
        )
        master, is_any_master = await resolve_booking_master(
            session,
            request.master_id,
            request.service_id,
            booking_date,
            start_time,
            ignore_lead_time=options.ignore_lead_time,
            now_salon=now_salon,
        )
        await ensure_master_interval_free(session, master, booking_date, start_time, end_time)

        clean_name, clean_phone, clean_comment = normalize_client_contact(
            request.client_name, request.client_phone, request.comment
        )
        user = await get_or_update_client_user(
            session, user, client_telegram_id, clean_name, clean_phone
        )

        now_utc = datetime.now(UTC)
        booking = build_booking_entity(
            user=user,
            master=master,
            service=service,
            booking_date=request.booking_date,
            start_time=request.start_time,
            end_time=end_time,
            is_any_master=is_any_master,
            auto_confirm=options.auto_confirm,
            clean_name=clean_name,
            clean_phone=clean_phone,
            clean_comment=clean_comment,
            now_salon=now_salon,
            now_utc=now_utc,
        )
        master_name = master.full_name
        session.add(booking)
        outbox_entry: NotificationOutbox | None = None
        try:
            await session.flush()
            outbox_entry = enqueue_booking_creation_records(
                session,
                booking,
                client_telegram_id=request.client_telegram_id,
                outbox_event_type=options.outbox_event_type,
                actor_admin_id=options.actor_admin_id,
                auto_confirm=options.auto_confirm,
                idempotency_key=options.idempotency_key,
                idempotency_hash=options.idempotency_hash,
                master_id=master.id,
                now_utc=now_utc,
                existing_idem=existing_idem,
            )
            await session.commit()
        except IntegrityError as e:
            await session.rollback()
            conflict = translate_booking_integrity_error(
                e, start_time=start_time, end_time=end_time, master_name=master_name
            )
            if conflict is not None:
                raise conflict from e
            logger.error(
                f"Неожиданная ошибка целостности БД при создании брони "
                f"({type(e).__name__}: {sqlite_error_name(e)})"
            )
            raise

        logger.info(
            f"Booking created #{booking.id}: user_id={user.id} (phone={mask_phone(clean_phone)}) -> "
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
    now_salon: datetime | None = None,
) -> str | None:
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
    outbox_payload: dict[str, Any] | None = None,
    enqueue_outbox: bool = True,
    expected_version: str | None = None,
) -> BookingMutationResult:
    async with booking_record_write(session, booking_id) as booking:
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
            if not booking.client_user or booking.client_user.telegram_id != actor_telegram_id:
                raise DomainPermissionError("Вы можете отменять только свои собственные записи")

            cancel_block_reason = get_client_cancel_block_reason(booking)
            if cancel_block_reason is not None:
                raise ValueError(cancel_block_reason)

            booking.status = "cancelled_by_client"

        outbox_entry: NotificationOutbox | None = None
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
            outbox_entry = add_outbox_event(session, "booking_cancelled", booking.id, event_payload)

        await session.commit()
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

    async with booking_record_write(session, booking_id) as booking:
        if not booking:
            raise EntityNotFoundError("Запись не найдена")

        if booking.status == "confirmed":
            return BookingMutationResult(booking=booking, outbox_id=None, changed=False)

        if booking.status != "pending":
            raise ValueError(f"Невозможно подтвердить запись в статусе '{booking.status}'")

        if datetime.combine(booking.booking_date, booking.start_time) <= get_salon_now():
            raise ValueError("Нельзя подтвердить просроченную запись после времени её начала")

        confirmed_at = next_confirmed_at(booking.confirmed_at)
        booking.status = "confirmed"
        booking.confirmed_at = confirmed_at
        booking.assignment_deadline = None
        booking.client_reassign_deadline = None
        booking.deadline_tz = None
        outbox_entry: NotificationOutbox | None = None
        if enqueue_outbox:
            outbox_entry = add_outbox_event(
                session,
                "booking_confirmed",
                booking.id,
                {
                    "master_id": booking.master_id,
                    "confirmed_at": format_utc_iso(confirmed_at),
                    "sync_cards": sync_cards,
                },
            )
        await session.commit()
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

    async with booking_record_write(session, booking_id) as booking:
        if not booking:
            raise EntityNotFoundError("Запись не найдена")

        if booking.status not in ("confirmed", "pending"):
            raise ValueError(f"Невозможно завершить запись в статусе '{booking.status}'")

        if datetime.combine(booking.booking_date, booking.start_time) > get_salon_now():
            raise ValueError("Нельзя завершить визит раньше времени его начала")

        booking.status = "completed"
        outbox_entry: NotificationOutbox | None = None
        if enqueue_outbox:
            outbox_entry = add_outbox_event(session, "booking_completed", booking.id, {"sync_cards": True})
        await session.commit()
        logger.info(f"Booking #{booking.id} marked as completed by admin {admin_telegram_id}")
        return BookingMutationResult(
            booking=booking,
            outbox_id=outbox_entry.id if outbox_entry is not None else None,
        )
