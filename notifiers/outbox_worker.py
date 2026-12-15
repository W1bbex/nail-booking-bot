from typing import Any, Set

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.logger import setup_logger
from core.models import Booking, NotificationOutbox
from notifiers.booking_notifier import (
    notify_booking_auto_assigned,
    notify_booking_awaiting_broadcast,
    notify_booking_cancelled,
    notify_booking_completed,
    notify_booking_confirmed,
    notify_booking_created,
    notify_booking_expired_cancelled,
    notify_booking_reassigned,
    notify_client_accepted_any_master,
    notify_manual_booking_created,
    notify_master_claimed,
    notify_master_declined,
)
from notifiers.outbox_store import (
    claim_outbox_with_lease,
    extract_int_list,
    extract_str_list,
    fetch_due_outbox_entries,
    is_outbox_event_stale,
    mark_outbox_terminal,
    parse_outbox_payload,
    sync_outbox_delivery,
)

logger = setup_logger("outbox_worker")

# Backward-compatible alias for unit tests importing _is_outbox_event_stale directly.
_is_outbox_event_stale = is_outbox_event_stale


async def process_notification_outbox(
    session: AsyncSession,
    bot: Any,
    *,
    limit: int = 20,
) -> int:
    """Claim and dispatch due pending/expired-lease NotificationOutbox entries."""
    if not bot:
        return 0
    due_rows = await fetch_due_outbox_entries(session, limit=limit)
    entry_ids = [int(item.id) for item in due_rows]
    processed = 0
    for entry_id in entry_ids:
        lease_until = None
        try:
            lease_until = await claim_outbox_with_lease(session, entry_id)
            if lease_until is None:
                continue

            entry = (
                await session.execute(
                    select(NotificationOutbox)
                    .where(NotificationOutbox.id == entry_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if entry is None:
                continue

            booking = (
                await session.execute(
                    select(Booking)
                    .options(
                        selectinload(Booking.client_user),
                        selectinload(Booking.master),
                        selectinload(Booking.service),
                    )
                    .where(Booking.id == entry.booking_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if booking is None:
                await mark_outbox_terminal(
                    session,
                    entry_id,
                    status="failed",
                    last_error="Booking record not found",
                    expected_lease=lease_until,
                )
                continue

            payload, valid_payload = parse_outbox_payload(entry.payload_json)
            if not valid_payload:
                await mark_outbox_terminal(
                    session,
                    entry_id,
                    status="failed",
                    last_error="Invalid outbox payload_json structure",
                    expected_lease=lease_until,
                )
                processed += 1
                continue

            if is_outbox_event_stale(
                entry.event_type,
                payload,
                booking.status,
                booking_master_id=booking.master_id,
                booking_confirmed_at=booking.confirmed_at,
                booking_date=booking.booking_date,
                booking_start_time=booking.start_time,
                booking_declined_master_ids=booking.declined_master_ids,
                booking_client_reassign_deadline=booking.client_reassign_deadline,
                booking_assignment_deadline=booking.assignment_deadline,
            ):
                await mark_outbox_terminal(
                    session,
                    entry_id,
                    status="skipped",
                    last_error=(
                        f"Superseded: booking status is '{booking.status}', master_id={booking.master_id}"
                    ),
                    expected_lease=lease_until,
                )
                processed += 1
                continue

            handled_list, _ = extract_str_list(payload, "handled_keys")
            skip_keys: Set[Any] = set(handled_list)
            exclude_ids = extract_int_list(payload, "exclude_ids")

            if entry.event_type == "booking_created":
                await notify_booking_created(
                    session,
                    bot,
                    booking,
                    client_telegram_id=payload.get("client_telegram_id"),
                    sync_cards=bool(payload.get("sync_cards", False)),
                    exclude_ids=exclude_ids,
                    dedup_sent=True,
                    outbox_id=entry_id,
                    skip_keys=skip_keys,
                    _already_claimed=True,
                    _claimed_lease=lease_until,
                )
            elif entry.event_type == "manual_booking_created":
                await notify_manual_booking_created(
                    session,
                    bot,
                    booking,
                    actor_admin_id=payload.get("actor_admin_id"),
                    dedup_sent=True,
                    outbox_id=entry_id,
                    skip_keys=skip_keys,
                    _already_claimed=True,
                    _claimed_lease=lease_until,
                )
            elif entry.event_type == "booking_confirmed":
                await notify_booking_confirmed(
                    session,
                    bot,
                    booking,
                    sync_cards=bool(payload.get("sync_cards", False)),
                    outbox_id=entry_id,
                    skip_keys=skip_keys,
                    _already_claimed=True,
                    _claimed_lease=lease_until,
                )
            elif entry.event_type == "booking_cancelled":
                await notify_booking_cancelled(
                    session,
                    bot,
                    booking,
                    actor_role=payload.get("actor_role", "client"),
                    alert_admins=bool(payload.get("alert_admins", True)),
                    alert_client=bool(payload.get("alert_client", True)),
                    sync_cards=bool(payload.get("sync_cards", False)),
                    outbox_id=entry_id,
                    skip_keys=skip_keys,
                    _already_claimed=True,
                    _claimed_lease=lease_until,
                )
            elif entry.event_type == "booking_reassigned":
                await notify_booking_reassigned(
                    session,
                    bot,
                    booking,
                    sync_cards=bool(payload.get("sync_cards", True)),
                    dedup_sent=True,
                    outbox_id=entry_id,
                    skip_keys=skip_keys,
                    _already_claimed=True,
                    _claimed_lease=lease_until,
                )
            elif entry.event_type == "booking_completed":
                await notify_booking_completed(
                    session,
                    bot,
                    booking,
                    sync_cards=bool(payload.get("sync_cards", True)),
                    outbox_id=entry_id,
                    skip_keys=skip_keys,
                    _already_claimed=True,
                    _claimed_lease=lease_until,
                )
            elif entry.event_type == "booking_claimed":
                await notify_master_claimed(
                    session,
                    bot,
                    booking,
                    claimer_telegram_id=int(payload.get("claimer_telegram_id") or 0),
                    sync_cards=bool(payload.get("sync_cards", True)),
                    dedup_sent=True,
                    outbox_id=entry_id,
                    skip_keys=skip_keys,
                    _already_claimed=True,
                    _claimed_lease=lease_until,
                )
            elif entry.event_type == "booking_declined":
                await notify_master_declined(
                    session,
                    bot,
                    booking,
                    flow_status=str(payload.get("flow_status") or ""),
                    master_name=str(payload.get("master_name") or "Мастер"),
                    sync_cards=bool(payload.get("sync_cards", True)),
                    dedup_sent=True,
                    outbox_id=entry_id,
                    skip_keys=skip_keys,
                    _already_claimed=True,
                    _claimed_lease=lease_until,
                )
            elif entry.event_type == "client_accepted_any_master":
                await notify_client_accepted_any_master(
                    session,
                    bot,
                    booking,
                    exclude_ids=exclude_ids,
                    sync_cards=bool(payload.get("sync_cards", True)),
                    dedup_sent=True,
                    outbox_id=entry_id,
                    skip_keys=skip_keys,
                    _already_claimed=True,
                    _claimed_lease=lease_until,
                )
            elif entry.event_type == "booking_awaiting_broadcast":
                await notify_booking_awaiting_broadcast(
                    session,
                    bot,
                    booking,
                    exclude_ids=exclude_ids,
                    sync_cards=bool(payload.get("sync_cards", True)),
                    dedup_sent=True,
                    outbox_id=entry_id,
                    skip_keys=skip_keys,
                    _already_claimed=True,
                    _claimed_lease=lease_until,
                )
            elif entry.event_type == "booking_auto_assigned":
                await notify_booking_auto_assigned(
                    session,
                    bot,
                    booking,
                    client_telegram_id=payload.get("client_telegram_id"),
                    master_name=payload.get("master_name"),
                    sync_cards=bool(payload.get("sync_cards", True)),
                    dedup_sent=True,
                    outbox_id=entry_id,
                    skip_keys=skip_keys,
                    _already_claimed=True,
                    _claimed_lease=lease_until,
                )
            elif entry.event_type == "booking_expired_cancelled":
                await notify_booking_expired_cancelled(
                    session,
                    bot,
                    booking,
                    sync_cards=bool(payload.get("sync_cards", True)),
                    dedup_sent=True,
                    outbox_id=entry_id,
                    skip_keys=skip_keys,
                    _already_claimed=True,
                    _claimed_lease=lease_until,
                )
            else:
                await mark_outbox_terminal(
                    session,
                    entry_id,
                    status="failed",
                    last_error=f"Unknown event_type: {entry.event_type}",
                    expected_lease=lease_until,
                )
            processed += 1
        except Exception as err:
            logger.error(f"Outbox entry #{entry_id} failed unexpectedly: {err}", exc_info=True)
            try:
                if session.in_transaction():
                    await session.rollback()
            except Exception:
                pass
            if lease_until is not None:
                try:
                    await sync_outbox_delivery(
                        session,
                        None,
                        "",
                        [f"worker:{err}"],
                        outbox_id=entry_id,
                        expected_lease=lease_until,
                    )
                except Exception as sync_err:
                    logger.warning(f"Could not release failed outbox entry #{entry_id}: {sync_err}")
    return processed
