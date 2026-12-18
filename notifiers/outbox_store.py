"""Transactional outbox persistence, lease claiming, and delivery outcome sync."""
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, cast

from sqlalchemy import and_, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from core.models import NotificationOutbox
from notifiers.outbox_staleness import (
    BookingStalenessSnapshot as BookingStalenessSnapshot,
)
from notifiers.outbox_staleness import (
    extract_int_list as extract_int_list,
)
from notifiers.outbox_staleness import (
    extract_str_list as extract_str_list,
)
from notifiers.outbox_staleness import (
    is_booking_event_stale as is_booking_event_stale,
)
from notifiers.outbox_staleness import (
    is_outbox_event_stale as is_outbox_event_stale,
)
from notifiers.outbox_staleness import (
    parse_outbox_payload as parse_outbox_payload,
)

OUTBOX_LEASE_SECONDS = 90
MAX_RETRY_AFTER_SECONDS = 3600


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
