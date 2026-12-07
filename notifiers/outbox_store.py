import json
from datetime import timedelta
from typing import Any, Dict, List, Optional, Set, cast

from sqlalchemy import and_, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from core.models import NotificationOutbox, utc_now

OUTBOX_LEASE_SECONDS = 90


async def claim_outbox_entry(
    session: AsyncSession,
    outbox_id: int,
    *,
    lease_seconds: int = OUTBOX_LEASE_SECONDS,
) -> bool:
    """Atomically claim a pending or expired-processing NotificationOutbox row before Telegram I/O."""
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
    return cast(CursorResult[Any], result).rowcount == 1


async def claim_outbox_if_needed(
    session: AsyncSession,
    outbox_id: Optional[int],
    already_claimed: bool,
) -> bool:
    if outbox_id is not None and not already_claimed:
        return await claim_outbox_entry(session, outbox_id)
    return True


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
    handled_chats: Optional[Set[int]] = None,
    handled_keys: Optional[Set[str]] = None,
    permanent_errors: Optional[List[str]] = None,
    max_attempts: int = 10,
) -> None:
    """Update outbox delivery status, handled_keys deduplication state, and retry backoff."""
    if not booking_id and outbox_id is None:
        return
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
        return

    if handled_keys or handled_chats:
        try:
            payload = json.loads(row.payload_json or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except ValueError:
            payload = {}
        if handled_keys:
            prev_keys = {str(x) for x in payload.get("handled_keys", []) if isinstance(x, str)}
            payload["handled_keys"] = sorted(prev_keys | handled_keys)
        if handled_chats:
            prev = {int(x) for x in payload.get("handled_chats", []) if isinstance(x, int)}
            payload["handled_chats"] = sorted(prev | handled_chats)
        row.payload_json = json.dumps(payload, ensure_ascii=False)

    now = utc_now()
    all_errors = list(errors) + list(permanent_errors or [])
    if not errors and not permanent_errors:
        row.status = "sent"
        row.sent_at = now
        row.next_attempt_at = None
        row.last_error = None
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
            delay_s = min(300, 15 * (2 ** min(row.attempts, 5)))
            row.next_attempt_at = now + timedelta(seconds=delay_s)
    await session.commit()
