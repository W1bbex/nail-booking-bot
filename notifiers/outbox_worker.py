import json
from typing import Any, Dict, Set

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.models import Booking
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
from notifiers.outbox_store import claim_outbox_with_lease, fetch_due_outbox_entries


def _is_outbox_event_stale(
    event_type: str,
    payload: Dict[str, Any],
    booking_status: str,
) -> bool:
    """Return True when a queued transitional notification has been superseded by a newer booking status."""
    expected_by_event = {
        "booking_created": {"pending"},
        "manual_booking_created": {"confirmed"},
        "booking_confirmed": {"confirmed"},
        "booking_claimed": {"confirmed"},
        "booking_auto_assigned": {"confirmed"},
        "booking_reassigned": {"confirmed"},
        "client_accepted_any_master": {"pending"},
        "booking_awaiting_broadcast": {"pending"},
        "booking_completed": {"completed"},
        "booking_cancelled": {"cancelled_by_client", "cancelled_by_admin"},
        "booking_expired_cancelled": {"cancelled_by_client", "cancelled_by_admin"},
    }
    if event_type == "booking_declined":
        flow_status = str(payload.get("flow_status") or "")
        if flow_status == "declined_specific":
            return booking_status != "awaiting_client_choice"
        if flow_status in ("declined_any", "declined_broadcast"):
            return booking_status != "pending"
        if flow_status == "all_declined":
            return booking_status != "cancelled_by_admin"
        return False

    allowed = expected_by_event.get(event_type)
    if allowed is None:
        return False
    return booking_status not in allowed


async def process_notification_outbox(
    session: AsyncSession,
    bot: Any,
    *,
    limit: int = 20,
) -> int:
    """Claim and dispatch due pending/expired-lease NotificationOutbox entries."""
    if not bot:
        return 0
    rows = await fetch_due_outbox_entries(session, limit=limit)
    processed = 0
    for entry in rows:
        lease_until = await claim_outbox_with_lease(session, entry.id)
        if lease_until is None:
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
            )
        ).scalar_one_or_none()
        if booking is None:
            entry.status = "failed"
            entry.next_attempt_at = None
            entry.last_error = "Booking record not found"
            await session.commit()
            continue

        try:
            payload = json.loads(entry.payload_json or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except ValueError:
            payload = {}

        if _is_outbox_event_stale(entry.event_type, payload, booking.status):
            entry.status = "skipped"
            entry.next_attempt_at = None
            entry.last_error = f"Superseded: booking status is '{booking.status}'"
            await session.commit()
            processed += 1
            continue

        skip_keys: Set[Any] = {
            str(x) for x in payload.get("handled_keys", []) if isinstance(x, str)
        } | {
            int(x) for x in payload.get("handled_chats", []) if isinstance(x, int)
        }

        if entry.event_type == "booking_created":
            await notify_booking_created(
                session,
                bot,
                booking,
                client_telegram_id=payload.get("client_telegram_id"),
                dedup_sent=True,
                outbox_id=entry.id,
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
                outbox_id=entry.id,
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
                outbox_id=entry.id,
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
                outbox_id=entry.id,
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
                outbox_id=entry.id,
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
                outbox_id=entry.id,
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
                outbox_id=entry.id,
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
                outbox_id=entry.id,
                skip_keys=skip_keys,
                _already_claimed=True,
                _claimed_lease=lease_until,
            )
        elif entry.event_type == "client_accepted_any_master":
            await notify_client_accepted_any_master(
                session,
                bot,
                booking,
                exclude_ids=payload.get("exclude_ids"),
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_keys=skip_keys,
                _already_claimed=True,
                _claimed_lease=lease_until,
            )
        elif entry.event_type == "booking_awaiting_broadcast":
            await notify_booking_awaiting_broadcast(
                session,
                bot,
                booking,
                exclude_ids=payload.get("exclude_ids"),
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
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
                outbox_id=entry.id,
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
                outbox_id=entry.id,
                skip_keys=skip_keys,
                _already_claimed=True,
                _claimed_lease=lease_until,
            )
        else:
            entry.status = "failed"
            entry.next_attempt_at = None
            entry.last_error = f"Unknown event_type: {entry.event_type}"
            await session.commit()
        processed += 1
    return processed
