"""Master booking actions: claim and decline workflows."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_deadlines import (
    calculate_assignment_deadline,
    format_utc_iso,
    is_deadline_expired,
    next_confirmed_at,
    parse_declined_master_ids,
    store_elapsed_deadline,
)
from core.booking_guards import add_outbox_event, find_master_slot_conflict
from core.booking_service import MasterActionResult
from core.config import get_salon_now, salon_local_to_utc
from core.db_transactions import booking_record_write
from core.logger import setup_logger
from core.models import (
    Booking,
    Master,
    NotificationOutbox,
    build_booking_version_token,
)
from core.schedule_service import get_free_active_masters
from core.sqlite_errors import is_active_slot_integrity_error

logger = setup_logger("master_actions_service")


def get_master_decline_block_reason(
    booking: Booking,
    *,
    now_salon: datetime | None = None,
) -> str | None:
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
    now_salon: datetime | None = None,
) -> bool:
    """Return True when the booking may still be declined by a master."""
    return get_master_decline_block_reason(booking, now_salon=now_salon) is None


def _validate_confirmed_claim(booking: Booking, master: Master) -> MasterActionResult:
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


def _validate_pending_claim_rules(
    booking: Booking,
    master: Master,
    now_salon: datetime,
) -> MasterActionResult | None:
    if booking.status != "pending":
        return MasterActionResult(
            ok=False,
            message=f"Невозможно принять заказ в статусе '{booking.status}'",
            booking=booking,
            stale_card=True,
        )
    if is_deadline_expired(booking.client_reassign_deadline, booking.deadline_tz, now_salon=now_salon):
        return MasterActionResult(
            ok=False,
            message="Время на выбор другого мастера истекло.",
            booking=booking,
            stale_card=True,
        )
    if datetime.combine(booking.booking_date, booking.start_time) <= now_salon:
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
    if master.id in parse_declined_master_ids(booking.declined_master_ids):
        return MasterActionResult(
            ok=False,
            message="Вы ранее отказались от этой заявки",
            booking=booking,
            stale_card=True,
        )
    return None


async def _validate_master_claim(
    session: AsyncSession,
    booking: Booking | None,
    master: Master | None,
    now_salon: datetime,
) -> MasterActionResult | None:
    if not master:
        return MasterActionResult(ok=False, message="Вы не зарегистрированы как мастер студии")
    if not booking:
        return MasterActionResult(ok=False, message="Запись не найдена", stale_card=True)
    if booking.status == "confirmed":
        return _validate_confirmed_claim(booking, master)
    rejection = _validate_pending_claim_rules(booking, master, now_salon)
    if rejection is not None:
        return rejection

    conflict, blocked = await find_master_slot_conflict(session, master.id, booking)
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
    return None


async def claim_booking_by_master(
    session: AsyncSession,
    booking_id: int,
    master_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
    now_salon: datetime | None = None,
) -> MasterActionResult:
    async with booking_record_write(session, booking_id) as booking:
        master = (
            await session.execute(
                select(Master).where(
                    Master.telegram_id == master_telegram_id,
                    Master.is_active.is_(True),
                    Master.archived_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        current = now_salon or get_salon_now()
        rejected = await _validate_master_claim(session, booking, master, current)
        if rejected is not None:
            return rejected

        assert master is not None and booking is not None
        confirmed_at = next_confirmed_at(booking.confirmed_at)
        booking.master_id = master.id
        booking.master = master
        booking.status = "confirmed"
        booking.confirmed_at = confirmed_at
        booking.assignment_deadline = None
        booking.client_reassign_deadline = None
        booking.deadline_tz = None
        outbox_entry: NotificationOutbox | None = None
        if enqueue_outbox:
            outbox_entry = add_outbox_event(
                session,
                "booking_claimed",
                booking.id,
                {
                    "claimer_telegram_id": master_telegram_id,
                    "master_id": master.id,
                    "confirmed_at": format_utc_iso(confirmed_at),
                    "sync_cards": True,
                },
            )
        try:
            await session.commit()
        except IntegrityError as e:
            await session.rollback()
            if is_active_slot_integrity_error(e):
                return MasterActionResult(
                    ok=False,
                    message="У вас уже есть другая запись в это время",
                    booking=None,
                )
            logger.error(f"Unexpected DB integrity error while claiming booking #{booking_id} ({type(e).__name__})")
            raise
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
    cur_declined = parse_declined_master_ids(booking.declined_master_ids)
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
        add_outbox_event(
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
    now_salon: datetime,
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
        booking.assignment_deadline, booking.deadline_tz = calculate_assignment_deadline(
            booking.booking_date, booking.start_time, now_salon=now_salon
        )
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
        add_outbox_event(
            session,
            "booking_declined",
            booking.id,
            {
                "flow_status": flow_status,
                "master_name": master_name,
                "booking_date": booking.booking_date.isoformat(),
                "start_time": booking.start_time.strftime("%H:%M"),
                "assignment_deadline": (
                    format_utc_iso(booking.assignment_deadline)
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
    now_salon: datetime,
) -> MasterActionResult:
    # Give client 10 minutes to choose another option or wait for auto-broadcast, capped at visit start
    booking.status = "awaiting_client_choice"
    visit_start_utc = salon_local_to_utc(booking.booking_date, booking.start_time)
    booking.client_reassign_deadline, booking.deadline_tz = store_elapsed_deadline(
        now_salon, 10, latest=visit_start_utc
    )
    outbox_entry = (
        add_outbox_event(
            session,
            "booking_declined",
            booking.id,
            {
                "flow_status": "declined_specific",
                "master_name": master_name,
                "booking_date": booking.booking_date.isoformat(),
                "start_time": booking.start_time.strftime("%H:%M"),
                "declined_master_ids": booking.declined_master_ids or "",
                "client_reassign_deadline": format_utc_iso(booking.client_reassign_deadline),
                "sync_cards": True,
            },
        )
        if enqueue_outbox
        else None
    )
    await session.commit()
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
    expected_version: str | None = None,
    now_salon: datetime | None = None,
) -> MasterActionResult:
    async with booking_record_write(session, booking_id) as booking:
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

        if not booking:
            return MasterActionResult(ok=False, message="Запись не найдена", stale_card=True)

        if expected_version is not None and build_booking_version_token(booking) != expected_version:
            return MasterActionResult(
                ok=False,
                message="Параметры заказа изменились (например, визит был перенесён). Откройте актуальную карточку.",
                booking=booking,
                stale_card=True,
            )

        current = now_salon or get_salon_now()
        block_reason = get_master_decline_block_reason(booking, now_salon=current)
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

        cur_declined = parse_declined_master_ids(booking.declined_master_ids)
        if master.id not in cur_declined:
            cur_declined.append(master.id)
        booking.declined_master_ids = ",".join(str(x) for x in cur_declined)
        booking.confirmed_at = None

        if booking.is_any_master:
            return await _decline_assigned_any_master(
                session, booking, cur_declined, master_name, enqueue_outbox, current
            )
        return await _decline_specific_master(session, booking, master_name, enqueue_outbox, current)
