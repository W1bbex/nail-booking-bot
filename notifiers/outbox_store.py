import json
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple, cast

from sqlalchemy import and_, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from core.models import NotificationOutbox, utc_now

OUTBOX_LEASE_SECONDS = 90
MAX_RETRY_AFTER_SECONDS = 3600


async def claim_outbox_with_lease(
    session: AsyncSession,
    outbox_id: int,
    *,
    lease_seconds: int = OUTBOX_LEASE_SECONDS,
) -> Optional[datetime]:
    """Atomically claim a due/expired NotificationOutbox row and return its lease deadline."""
    now = utc_now()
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
    )
    result = await session.execute(stmt)
    await session.commit()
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
    now = utc_now()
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
        )
    ).scalars().all()
    return list(rows)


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
    """Update outbox delivery status, handled_keys deduplication state, and retry backoff."""
    if not booking_id and outbox_id is None:
        return False
    if outbox_id is not None:
        row = (
            await session.execute(
                select(NotificationOutbox).where(NotificationOutbox.id == outbox_id)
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
            )
        ).scalars().first()
    if row is None:
        return False

    if expected_lease is not None:
        cur_lease = row.next_attempt_at.replace(tzinfo=None) if row.next_attempt_at is not None else None
        exp_lease = expected_lease.replace(tzinfo=None)
        if row.status != "processing" or cur_lease != exp_lease:
            return False

    payload_changed = False
    try:
        payload = json.loads(row.payload_json or "{}")
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        payload = {}

    if handled_keys:
        prev_keys = {str(x) for x in payload.get("handled_keys", []) if isinstance(x, str)}
        merged_keys = sorted(prev_keys | handled_keys)
        if merged_keys != payload.get("handled_keys"):
            payload["handled_keys"] = merged_keys
            payload_changed = True

    stored_perm = [str(x) for x in payload.get("permanent_errors", []) if isinstance(x, str)]
    if permanent_errors:
        for err_msg in permanent_errors:
            if err_msg not in stored_perm:
                stored_perm.append(err_msg)
        stored_perm = stored_perm[-20:]
        payload["permanent_errors"] = stored_perm
        payload_changed = True

    if payload_changed:
        row.payload_json = json.dumps(payload, ensure_ascii=False)

    now = utc_now()
    all_errors = list(errors) + stored_perm
    if not errors and not permanent_errors:
        row.status = "sent"
        row.sent_at = now
        row.next_attempt_at = None
        row.last_error = (
            f"Partial permanent errors: {'; '.join(stored_perm)}"[:500]
            if stored_perm
            else None
        )
    elif not errors and permanent_errors:
        row.attempts = int(row.attempts or 0) + 1
        row.last_error = "; ".join(all_errors)[:500]
        row.status = "failed"
        row.next_attempt_at = None
    else:
        row.attempts = int(row.attempts or 0) + 1
        row.last_error = "; ".join(all_errors)[:500]
        if row.attempts >= max_attempts:
            row.status = "failed"
            row.next_attempt_at = None
        else:
            row.status = "pending"
            backoff_s = min(300, 15 * (2 ** min(row.attempts, 5)))
            if retry_after is not None and not isinstance(retry_after, bool) and retry_after > 0:
                delay_s = max(backoff_s, min(int(retry_after), MAX_RETRY_AFTER_SECONDS))
            else:
                delay_s = backoff_s
            row.next_attempt_at = now + timedelta(seconds=delay_s)
    await session.commit()
    return True
