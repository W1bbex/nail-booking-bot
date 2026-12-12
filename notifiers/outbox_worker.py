import json
from datetime import date, datetime, time, timezone
from typing import Any, Dict, Optional, Set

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

_CONFIRMED_ASSIGNMENT_EVENTS = {
    "manual_booking_created",
    "booking_confirmed",
    "booking_claimed",
    "booking_auto_assigned",
    "booking_reassigned",
}


def _normalize_utc_iso(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat(timespec="microseconds")


def _is_outbox_event_stale(
    event_type: str,
    payload: Dict[str, Any],
    booking_status: str,
    *,
    booking_master_id: Optional[int] = None,
    booking_confirmed_at: Optional[datetime] = None,
    booking_date: Optional[date] = None,
    booking_start_time: Optional[time] = None,
    booking_declined_master_ids: Optional[str] = None,
    booking_client_reassign_deadline: Optional[datetime] = None,
    booking_assignment_deadline: Optional[datetime] = None,
) -> bool:
    """Return True when a queued transitional notification has been superseded by a newer status or assignment."""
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
            if booking_status != "awaiting_client_choice":
                return True
        elif flow_status in ("declined_any", "declined_broadcast"):
            if booking_status != "pending":
                return True
        elif flow_status == "all_declined":
            if booking_status != "cancelled_by_admin":
                return True

        expected_date = payload.get("booking_date")
        if (
            isinstance(expected_date, str)
            and booking_date is not None
            and expected_date != booking_date.isoformat()
        ):
            return True
        expected_start_time = payload.get("start_time")
        if (
            isinstance(expected_start_time, str)
            and booking_start_time is not None
            and expected_start_time != booking_start_time.strftime("%H:%M")
        ):
            return True

        if flow_status == "declined_specific":
            expected_declined = payload.get("declined_master_ids")
            if (
                isinstance(expected_declined, str)
                and booking_declined_master_ids is not None
                and expected_declined != (booking_declined_master_ids or "")
            ):
                return True
            expected_reassign_dl = _normalize_utc_iso(payload.get("client_reassign_deadline"))
            if expected_reassign_dl is not None and booking_client_reassign_deadline is not None:
                if expected_reassign_dl != _normalize_utc_iso(booking_client_reassign_deadline):
                    return True
        elif flow_status == "declined_any":
            expected_assign_dl = _normalize_utc_iso(payload.get("assignment_deadline"))
            if expected_assign_dl is not None and booking_assignment_deadline is not None:
                if expected_assign_dl != _normalize_utc_iso(booking_assignment_deadline):
                    return True
        return False

    allowed = expected_by_event.get(event_type)
    if allowed is None:
        return False
    if booking_status not in allowed:
        return True

    if event_type in _CONFIRMED_ASSIGNMENT_EVENTS:
        expected_master_id = payload.get("master_id")
        if (
            type(expected_master_id) is int
            and booking_master_id is not None
            and expected_master_id != booking_master_id
        ):
            return True
        expected_confirmed_at = _normalize_utc_iso(payload.get("confirmed_at"))
        if expected_confirmed_at is not None:
            actual_confirmed_at = _normalize_utc_iso(booking_confirmed_at)
            if actual_confirmed_at is None or expected_confirmed_at != actual_confirmed_at:
                return True
    return False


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

        if _is_outbox_event_stale(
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
            entry.status = "skipped"
            entry.next_attempt_at = None
            entry.last_error = (
                f"Superseded: booking status is '{booking.status}', master_id={booking.master_id}"
            )
            await session.commit()
            processed += 1
            continue

        skip_keys: Set[Any] = {
            str(x) for x in payload.get("handled_keys", []) if isinstance(x, str)
        }

        if entry.event_type == "booking_created":
            await notify_booking_created(
                session,
                bot,
                booking,
                client_telegram_id=payload.get("client_telegram_id"),
                sync_cards=bool(payload.get("sync_cards", False)),
                exclude_ids=payload.get("exclude_ids"),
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
