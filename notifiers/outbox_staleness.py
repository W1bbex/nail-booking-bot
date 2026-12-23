"""Pure outbox payload parsing and booking notification staleness predicates."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any

_CONFIRMED_ASSIGNMENT_EVENTS = {
    "manual_booking_created",
    "booking_confirmed",
    "booking_claimed",
    "booking_auto_assigned",
    "booking_reassigned",
}

_EXPECTED_STATUS_BY_EVENT: dict[str, set[str]] = {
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


@dataclass(frozen=True, slots=True)
class BookingStalenessSnapshot:
    """Typed booking state snapshot used to detect superseded outbox notifications."""

    status: str
    master_id: int | None = None
    confirmed_at: datetime | None = None
    booking_date: date | None = None
    start_time: time | None = None
    declined_master_ids: str | None = None
    client_reassign_deadline: datetime | None = None
    assignment_deadline: datetime | None = None

    @classmethod
    def from_booking(cls, booking: Any) -> BookingStalenessSnapshot:
        """Build a staleness snapshot from a Booking ORM instance."""
        return cls(
            status=booking.status,
            master_id=booking.master_id,
            confirmed_at=booking.confirmed_at,
            booking_date=booking.booking_date,
            start_time=booking.start_time,
            declined_master_ids=booking.declined_master_ids,
            client_reassign_deadline=booking.client_reassign_deadline,
            assignment_deadline=booking.assignment_deadline,
        )


def parse_outbox_payload(raw_json: str | None) -> tuple[dict[str, Any], bool]:
    """Safely parse outbox payload_json into a dict and report whether its top-level structure is valid."""
    if raw_json is None or not str(raw_json).strip():
        return {}, True
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return {}, False
    if not isinstance(parsed, dict):
        return {}, False
    return parsed, True


def extract_str_list(payload: dict[str, Any], key: str) -> tuple[list[str], bool]:
    """Extract a list of strings from payload[key], returning (items, needed_repair)."""
    if key not in payload:
        return [], False
    raw = payload.get(key)
    if not isinstance(raw, list):
        return [], True
    cleaned = [x for x in raw if isinstance(x, str)]
    return cleaned, len(cleaned) != len(raw)


def extract_int_list(payload: dict[str, Any], key: str) -> list[int] | None:
    """Extract an optional list of ints from payload[key], returning None if missing or non-list."""
    raw = payload.get(key)
    if not isinstance(raw, list):
        return None
    return [x for x in raw if isinstance(x, int) and not isinstance(x, bool)]


def _normalize_utc_iso(value: Any) -> str | None:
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
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt.isoformat(timespec="microseconds")


def _declined_flow_status_mismatch(flow_status: str, booking_status: str) -> bool:
    if flow_status == "declined_specific":
        return booking_status != "awaiting_client_choice"
    if flow_status in ("declined_any", "declined_broadcast"):
        return booking_status != "pending"
    if flow_status == "all_declined":
        return booking_status != "cancelled_by_admin"
    return False


def _deadline_matches(expected_raw: Any, actual_dt: datetime | None) -> bool:
    expected_dl = _normalize_utc_iso(expected_raw)
    if expected_dl is None:
        return True
    if actual_dt is None:
        return False
    return expected_dl == _normalize_utc_iso(actual_dt)


def _is_declined_event_stale(
    payload: dict[str, Any],
    snapshot: BookingStalenessSnapshot,
) -> bool:
    flow_status = str(payload.get("flow_status") or "")
    if _declined_flow_status_mismatch(flow_status, snapshot.status):
        return True

    expected_date = payload.get("booking_date")
    if (
        isinstance(expected_date, str)
        and snapshot.booking_date is not None
        and expected_date != snapshot.booking_date.isoformat()
    ):
        return True

    expected_start_time = payload.get("start_time")
    if (
        isinstance(expected_start_time, str)
        and snapshot.start_time is not None
        and expected_start_time != snapshot.start_time.strftime("%H:%M")
    ):
        return True

    if flow_status == "declined_specific":
        expected_declined = payload.get("declined_master_ids")
        if isinstance(expected_declined, str) and expected_declined != (snapshot.declined_master_ids or ""):
            return True
        if not _deadline_matches(payload.get("client_reassign_deadline"), snapshot.client_reassign_deadline):
            return True
    elif flow_status == "declined_any":
        if not _deadline_matches(payload.get("assignment_deadline"), snapshot.assignment_deadline):
            return True
    return False


def _is_confirmed_assignment_stale(
    payload: dict[str, Any],
    snapshot: BookingStalenessSnapshot,
) -> bool:
    expected_master_id = payload.get("master_id")
    if (
        type(expected_master_id) is int
        and snapshot.master_id is not None
        and expected_master_id != snapshot.master_id
    ):
        return True
    expected_confirmed_at = _normalize_utc_iso(payload.get("confirmed_at"))
    if expected_confirmed_at is not None:
        actual_confirmed_at = _normalize_utc_iso(snapshot.confirmed_at)
        if actual_confirmed_at is None or expected_confirmed_at != actual_confirmed_at:
            return True
    return False


def _is_booking_created_stale(
    payload: dict[str, Any],
    snapshot: BookingStalenessSnapshot,
) -> bool:
    expected_date = payload.get("booking_date")
    if (
        isinstance(expected_date, str)
        and snapshot.booking_date is not None
        and expected_date != snapshot.booking_date.isoformat()
    ):
        return True
    expected_start_time = payload.get("start_time")
    if (
        isinstance(expected_start_time, str)
        and snapshot.start_time is not None
        and expected_start_time != snapshot.start_time.strftime("%H:%M")
    ):
        return True
    expected_master_id = payload.get("master_id")
    if (
        type(expected_master_id) is int
        and snapshot.master_id is not None
        and expected_master_id != snapshot.master_id
    ):
        return True
    return False


def is_booking_event_stale(
    event_type: str,
    payload: dict[str, Any],
    snapshot: BookingStalenessSnapshot,
) -> bool:
    """Return True when a queued transitional notification has been superseded by newer booking state."""
    if event_type == "booking_declined":
        return _is_declined_event_stale(payload, snapshot)

    allowed = _EXPECTED_STATUS_BY_EVENT.get(event_type)
    if allowed is None:
        return False
    if snapshot.status not in allowed:
        return True

    if event_type == "booking_created":
        return _is_booking_created_stale(payload, snapshot)
    if event_type in _CONFIRMED_ASSIGNMENT_EVENTS:
        return _is_confirmed_assignment_stale(payload, snapshot)
    return False


def is_outbox_event_stale(
    event_type: str,
    payload: dict[str, Any],
    booking_status: str,
    *,
    booking_master_id: int | None = None,
    booking_confirmed_at: datetime | None = None,
    booking_date: date | None = None,
    booking_start_time: time | None = None,
    booking_declined_master_ids: str | None = None,
    booking_client_reassign_deadline: datetime | None = None,
    booking_assignment_deadline: datetime | None = None,
) -> bool:
    """Return True when a queued transitional notification has been superseded by a newer status or assignment."""
    snapshot = BookingStalenessSnapshot(
        status=booking_status,
        master_id=booking_master_id,
        confirmed_at=booking_confirmed_at,
        booking_date=booking_date,
        start_time=booking_start_time,
        declined_master_ids=booking_declined_master_ids,
        client_reassign_deadline=booking_client_reassign_deadline,
        assignment_deadline=booking_assignment_deadline,
    )
    return is_booking_event_stale(event_type, payload, snapshot)
