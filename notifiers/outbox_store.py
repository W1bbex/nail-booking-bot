import json
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, cast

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
            or_(
                and_(
                    NotificationOutbox.status == "pending",
                    or_(
                        NotificationOutbox.next_attempt_at.is_(None),
                        NotificationOutbox.next_attempt_at <= now,
                    ),
                ),
                and_(
                    NotificationOutbox.status == "processing",
                    or_(
                        NotificationOutbox.next_attempt_at.is_(None),
                        NotificationOutbox.next_attempt_at <= now,
                    ),
                ),
            ),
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
            .where(
                or_(
                    and_(
                        NotificationOutbox.status == "pending",
                        or_(
                            NotificationOutbox.next_attempt_at.is_(None),
                            NotificationOutbox.next_attempt_at <= now,
                        ),
                    ),
                    and_(
                        NotificationOutbox.status == "processing",
                        or_(
                            NotificationOutbox.next_attempt_at.is_(None),
                            NotificationOutbox.next_attempt_at <= now,
                        ),
                    ),
                )
            )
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
    if not booking_id and outbox_id is None:
        return False
    if outbox_id is not None:
        row = (
            await session.execute(
                select(NotificationOutbox)
                .where(NotificationOutbox.id == outbox_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
    else:
        row = (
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
    if row is None:
        return False

    exp_lease: Optional[datetime] = None
    if expected_lease is not None:
        exp_lease = expected_lease.replace(tzinfo=None)
        cur_lease = row.next_attempt_at.replace(tzinfo=None) if row.next_attempt_at is not None else None
        if row.status != "processing" or cur_lease != exp_lease:
            return False

    payload, valid_payload = parse_outbox_payload(row.payload_json)
    payload_changed = not valid_payload

    prev_key_list, keys_repaired = extract_str_list(payload, "handled_keys")
    if keys_repaired:
        payload["handled_keys"] = prev_key_list
        payload_changed = True

    if handled_keys:
        prev_keys = set(prev_key_list)
        merged_keys = sorted(prev_keys | handled_keys)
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

    now = _utc_now_naive()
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
    elif not errors and permanent_errors:
        update_values["attempts"] = int(row.attempts or 0) + 1
        update_values["last_error"] = "; ".join(all_errors)[:500]
        update_values["status"] = "failed"
        update_values["next_attempt_at"] = None
    else:
        next_attempts = int(row.attempts or 0) + 1
        update_values["attempts"] = next_attempts
        update_values["last_error"] = "; ".join(all_errors)[:500]
        if next_attempts >= max_attempts:
            update_values["status"] = "failed"
            update_values["next_attempt_at"] = None
        else:
            update_values["status"] = "pending"
            backoff_s = min(300, 15 * (2 ** min(next_attempts, 5)))
            if retry_after is not None and not isinstance(retry_after, bool) and retry_after > 0:
                delay_s = max(backoff_s, min(int(retry_after), MAX_RETRY_AFTER_SECONDS))
            else:
                delay_s = backoff_s
            update_values["next_attempt_at"] = now + timedelta(seconds=delay_s)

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
