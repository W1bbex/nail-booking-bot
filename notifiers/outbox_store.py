import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, cast

from sqlalchemy import and_, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from core.models import NotificationOutbox

OUTBOX_LEASE_SECONDS = 90
MAX_RETRY_AFTER_SECONDS = 3600

_CONFIRMED_ASSIGNMENT_EVENTS = {
    "manual_booking_created",
    "booking_confirmed",
    "booking_claimed",
    "booking_auto_assigned",
    "booking_reassigned",
}

_EXPECTED_STATUS_BY_EVENT: Dict[str, Set[str]] = {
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
    master_id: Optional[int] = None
    confirmed_at: Optional[datetime] = None
    booking_date: Optional[date] = None
    start_time: Optional[time] = None
    declined_master_ids: Optional[str] = None
    client_reassign_deadline: Optional[datetime] = None
    assignment_deadline: Optional[datetime] = None

    @classmethod
    def from_booking(cls, booking: Any) -> "BookingStalenessSnapshot":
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


@dataclass(frozen=True, slots=True)
class OutboxDeliveryOutcome:
    """Structured delivery outcome recorded into a NotificationOutbox entry."""

    errors: Sequence[str]
    handled_keys: Optional[Set[str]] = None
    permanent_errors: Optional[Sequence[str]] = None
    retry_after: Optional[int] = None
    expected_lease: Optional[datetime] = None
    max_attempts: int = 10


def _utc_now_naive() -> datetime:
    """Return current UTC time as a naive datetime matching SQLite DateTime columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_outbox_payload(raw_json: Optional[str]) -> Tuple[Dict[str, Any], bool]:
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


def extract_str_list(payload: Dict[str, Any], key: str) -> Tuple[List[str], bool]:
    """Extract a list of strings from payload[key], returning (items, needed_repair)."""
    if key not in payload:
        return [], False
    raw = payload.get(key)
    if not isinstance(raw, list):
        return [], True
    cleaned = [x for x in raw if isinstance(x, str)]
    return cleaned, len(cleaned) != len(raw)


def extract_int_list(payload: Dict[str, Any], key: str) -> Optional[List[int]]:
    """Extract an optional list of ints from payload[key], returning None if missing or non-list."""
    raw = payload.get(key)
    if not isinstance(raw, list):
        return None
    return [x for x in raw if isinstance(x, int) and not isinstance(x, bool)]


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


def _declined_flow_status_mismatch(flow_status: str, booking_status: str) -> bool:
    if flow_status == "declined_specific":
        return booking_status != "awaiting_client_choice"
    if flow_status in ("declined_any", "declined_broadcast"):
        return booking_status != "pending"
    if flow_status == "all_declined":
        return booking_status != "cancelled_by_admin"
    return False


def _deadline_matches(expected_raw: Any, actual_dt: Optional[datetime]) -> bool:
    expected_dl = _normalize_utc_iso(expected_raw)
    if expected_dl is not None and actual_dt is not None:
        return expected_dl == _normalize_utc_iso(actual_dt)
    return True


def _is_declined_event_stale(
    payload: Dict[str, Any],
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
        if (
            isinstance(expected_declined, str)
            and snapshot.declined_master_ids is not None
            and expected_declined != (snapshot.declined_master_ids or "")
        ):
            return True
        if not _deadline_matches(payload.get("client_reassign_deadline"), snapshot.client_reassign_deadline):
            return True
    elif flow_status == "declined_any":
        if not _deadline_matches(payload.get("assignment_deadline"), snapshot.assignment_deadline):
            return True
    return False


def _is_confirmed_assignment_stale(
    payload: Dict[str, Any],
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


def is_booking_event_stale(
    event_type: str,
    payload: Dict[str, Any],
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

    if event_type in _CONFIRMED_ASSIGNMENT_EVENTS:
        return _is_confirmed_assignment_stale(payload, snapshot)
    return False


def is_outbox_event_stale(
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


def _due_outbox_clause(now: datetime) -> Any:
    due_time = or_(
        NotificationOutbox.next_attempt_at.is_(None),
        NotificationOutbox.next_attempt_at <= now,
    )
    return or_(
        and_(NotificationOutbox.status == "pending", due_time),
        and_(NotificationOutbox.status == "processing", due_time),
    )


def _refresh_identity_entry(session: AsyncSession, outbox_id: int) -> None:
    """Expire any cached NotificationOutbox ORM instance in the session after SQL UPDATE."""
    for inst_state in list(session.identity_map.all_states()):
        key = inst_state.key
        if (
            key is not None
            and key[0] is NotificationOutbox
            and key[1] == (outbox_id,)
        ):
            obj = inst_state.obj()
            if obj is not None:
                session.expire(obj)


async def claim_outbox_with_lease(
    session: AsyncSession,
    outbox_id: int,
    *,
    lease_seconds: int = OUTBOX_LEASE_SECONDS,
) -> Optional[datetime]:
    """Atomically claim a due/expired NotificationOutbox row and return its lease deadline."""
    now = _utc_now_naive()
    lease_until = now + timedelta(seconds=lease_seconds)
    stmt = (
        update(NotificationOutbox)
        .where(
            NotificationOutbox.id == outbox_id,
            _due_outbox_clause(now),
        )
        .values(status="processing", next_attempt_at=lease_until)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(stmt)
    await session.commit()
    _refresh_identity_entry(session, outbox_id)
    if cast(CursorResult[Any], result).rowcount == 1:
        return lease_until
    return None


async def claim_outbox_entry(
    session: AsyncSession,
    outbox_id: int,
    *,
    lease_seconds: int = OUTBOX_LEASE_SECONDS,
) -> bool:
    """Atomically claim a pending or expired-processing NotificationOutbox row before Telegram I/O."""
    return (
        await claim_outbox_with_lease(session, outbox_id, lease_seconds=lease_seconds)
    ) is not None


async def claim_outbox_lease_if_needed(
    session: AsyncSession,
    outbox_id: Optional[int],
    already_claimed: bool,
) -> Tuple[bool, Optional[datetime]]:
    if outbox_id is not None and not already_claimed:
        lease_until = await claim_outbox_with_lease(session, outbox_id)
        return lease_until is not None, lease_until
    return True, None


async def claim_outbox_if_needed(
    session: AsyncSession,
    outbox_id: Optional[int],
    already_claimed: bool,
) -> bool:
    claimed, _lease = await claim_outbox_lease_if_needed(session, outbox_id, already_claimed)
    return claimed


async def fetch_due_outbox_entries(
    session: AsyncSession,
    *,
    limit: int = 20,
) -> List[NotificationOutbox]:
    """Select due pending or expired-lease NotificationOutbox entries ordered by ID."""
    now = _utc_now_naive()
    rows = (
        await session.execute(
            select(NotificationOutbox)
            .where(_due_outbox_clause(now))
            .order_by(NotificationOutbox.id)
            .limit(limit)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    return list(rows)


async def mark_outbox_terminal(
    session: AsyncSession,
    outbox_id: int,
    *,
    status: str,
    last_error: Optional[str] = None,
    expected_lease: Optional[datetime] = None,
) -> bool:
    """Atomically transition a NotificationOutbox entry to a terminal status such as skipped or failed."""
    conditions: List[Any] = [NotificationOutbox.id == outbox_id]
    if expected_lease is not None:
        exp_lease = expected_lease.replace(tzinfo=None)
        conditions.extend(
            [
                NotificationOutbox.status == "processing",
                NotificationOutbox.next_attempt_at == exp_lease,
            ]
        )
    stmt = (
        update(NotificationOutbox)
        .where(*conditions)
        .values(
            status=status,
            next_attempt_at=None,
            last_error=last_error[:500] if last_error is not None else None,
        )
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(stmt)
    if cast(CursorResult[Any], result).rowcount != 1:
        await session.rollback()
        return False
    await session.commit()
    _refresh_identity_entry(session, outbox_id)
    return True


async def enqueue_notification(
    session: AsyncSession,
    event_type: str,
    booking_id: int,
    payload: Optional[Dict[str, Any]] = None,
) -> NotificationOutbox:
    """Persist a pending notification event in the transactional outbox."""
    entry = NotificationOutbox(
        event_type=event_type,
        booking_id=booking_id,
        payload_json=json.dumps(payload or {}, ensure_ascii=False),
        status="pending",
    )
    session.add(entry)
    await session.commit()
    await session.refresh(entry)
    return entry


async def _load_outbox_row_for_sync(
    session: AsyncSession,
    booking_id: Optional[int],
    event_type: str,
    outbox_id: Optional[int],
) -> Optional[NotificationOutbox]:
    if outbox_id is not None:
        return (
            await session.execute(
                select(NotificationOutbox)
                .where(NotificationOutbox.id == outbox_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
    return (
        await session.execute(
            select(NotificationOutbox)
            .where(
                NotificationOutbox.booking_id == booking_id,
                NotificationOutbox.event_type == event_type,
                NotificationOutbox.status == "pending",
            )
            .order_by(NotificationOutbox.id)
            .execution_options(populate_existing=True)
        )
    ).scalars().first()


def _lease_matches(row: NotificationOutbox, exp_lease: Optional[datetime]) -> bool:
    if exp_lease is None:
        return True
    cur_lease = row.next_attempt_at.replace(tzinfo=None) if row.next_attempt_at is not None else None
    return row.status == "processing" and cur_lease == exp_lease


def _merge_delivery_payload(
    raw_json: Optional[str],
    handled_keys: Optional[Set[str]],
    permanent_errors: Optional[Sequence[str]],
) -> Tuple[Dict[str, Any], bool, List[str]]:
    payload, valid_payload = parse_outbox_payload(raw_json)
    payload_changed = not valid_payload

    prev_key_list, keys_repaired = extract_str_list(payload, "handled_keys")
    if keys_repaired:
        payload["handled_keys"] = prev_key_list
        payload_changed = True

    if handled_keys:
        merged_keys = sorted(set(prev_key_list) | handled_keys)
        if merged_keys != payload.get("handled_keys"):
            payload["handled_keys"] = merged_keys
            payload_changed = True

    stored_perm, perm_repaired = extract_str_list(payload, "permanent_errors")
    if perm_repaired:
        payload["permanent_errors"] = stored_perm
        payload_changed = True
    if permanent_errors:
        for err_msg in permanent_errors:
            if err_msg not in stored_perm:
                stored_perm.append(err_msg)
        stored_perm = stored_perm[-20:]
        payload["permanent_errors"] = stored_perm
        payload_changed = True

    return payload, payload_changed, stored_perm


def _build_sync_update_values(
    row: NotificationOutbox,
    outcome: OutboxDeliveryOutcome,
    stored_perm: List[str],
    payload: Dict[str, Any],
    payload_changed: bool,
    now: datetime,
) -> Dict[str, Any]:
    errors = outcome.errors
    permanent_errors = outcome.permanent_errors
    all_errors = list(errors) + stored_perm
    update_values: Dict[str, Any] = {}
    if payload_changed:
        update_values["payload_json"] = json.dumps(payload, ensure_ascii=False)

    if not errors and not permanent_errors:
        update_values["status"] = "sent"
        update_values["sent_at"] = now
        update_values["next_attempt_at"] = None
        update_values["last_error"] = (
            f"Partial permanent errors: {'; '.join(stored_perm)}"[:500]
            if stored_perm
            else None
        )
        return update_values

    next_attempts = int(row.attempts or 0) + 1
    update_values["attempts"] = next_attempts
    update_values["last_error"] = "; ".join(all_errors)[:500]

    if not errors and permanent_errors:
        update_values["status"] = "failed"
        update_values["next_attempt_at"] = None
        return update_values

    if next_attempts >= outcome.max_attempts:
        update_values["status"] = "failed"
        update_values["next_attempt_at"] = None
        return update_values

    update_values["status"] = "pending"
    backoff_s = min(300, 15 * (2 ** min(next_attempts, 5)))
    retry_after = outcome.retry_after
    if retry_after is not None and not isinstance(retry_after, bool) and retry_after > 0:
        delay_s = max(backoff_s, min(int(retry_after), MAX_RETRY_AFTER_SECONDS))
    else:
        delay_s = backoff_s
    update_values["next_attempt_at"] = now + timedelta(seconds=delay_s)
    return update_values


async def sync_outbox_delivery_outcome(
    session: AsyncSession,
    booking_id: Optional[int],
    event_type: str,
    outcome: OutboxDeliveryOutcome,
    *,
    outbox_id: Optional[int] = None,
) -> bool:
    """Update outbox delivery status, handled_keys deduplication state, and retry backoff atomically."""
    if not booking_id and outbox_id is None:
        return False
    row = await _load_outbox_row_for_sync(session, booking_id, event_type, outbox_id)
    if row is None:
        return False

    exp_lease = outcome.expected_lease.replace(tzinfo=None) if outcome.expected_lease is not None else None
    if not _lease_matches(row, exp_lease):
        return False

    payload, payload_changed, stored_perm = _merge_delivery_payload(
        row.payload_json,
        outcome.handled_keys,
        outcome.permanent_errors,
    )
    update_values = _build_sync_update_values(
        row,
        outcome,
        stored_perm,
        payload,
        payload_changed,
        _utc_now_naive(),
    )

    target_id = row.id
    where_clauses: List[Any] = [NotificationOutbox.id == target_id]
    if exp_lease is not None:
        where_clauses.extend(
            [
                NotificationOutbox.status == "processing",
                NotificationOutbox.next_attempt_at == exp_lease,
            ]
        )
    stmt = (
        update(NotificationOutbox)
        .where(*where_clauses)
        .values(**update_values)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(stmt)
    if cast(CursorResult[Any], result).rowcount != 1:
        await session.rollback()
        return False
    await session.commit()
    _refresh_identity_entry(session, target_id)
    return True


async def sync_outbox_delivery(
    session: AsyncSession,
    booking_id: Optional[int],
    event_type: str,
    errors: List[str],
    *,
    outbox_id: Optional[int] = None,
    handled_keys: Optional[Set[str]] = None,
    permanent_errors: Optional[List[str]] = None,
    retry_after: Optional[int] = None,
    expected_lease: Optional[datetime] = None,
    max_attempts: int = 10,
) -> bool:
    """Update outbox delivery status, handled_keys deduplication state, and retry backoff atomically."""
    outcome = OutboxDeliveryOutcome(
        errors=errors,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
        retry_after=retry_after,
        expected_lease=expected_lease,
        max_attempts=max_attempts,
    )
    return await sync_outbox_delivery_outcome(
        session,
        booking_id,
        event_type,
        outcome,
        outbox_id=outbox_id,
    )
