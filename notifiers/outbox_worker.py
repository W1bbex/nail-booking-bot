from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.logger import setup_logger
from core.models import Booking, NotificationOutbox
from notifiers.assignment_notifiers import (
    notify_booking_auto_assigned,
    notify_booking_awaiting_broadcast,
    notify_booking_expired_cancelled,
    notify_client_accepted_any_master,
    notify_master_claimed,
    notify_master_declined,
)
from notifiers.lifecycle_notifiers import (
    notify_booking_cancelled,
    notify_booking_completed,
    notify_booking_confirmed,
    notify_booking_created,
    notify_booking_reassigned,
    notify_manual_booking_created,
)
from notifiers.outbox_staleness import (
    BookingStalenessSnapshot,
    extract_int_list,
    extract_str_list,
    is_booking_event_stale,
    is_outbox_event_stale,
    parse_outbox_payload,
)
from notifiers.outbox_store import (
    OutboxDeliveryOutcome,
    claim_outbox_with_lease,
    fetch_due_outbox_entries,
    mark_outbox_terminal,
    sync_outbox_delivery_outcome,
)

logger = setup_logger("outbox_worker")

# Backward-compatible alias for unit tests importing _is_outbox_event_stale directly.
_is_outbox_event_stale = is_outbox_event_stale


@dataclass(frozen=True, slots=True)
class OutboxDispatchContext:
    """Typed context passed to outbox event handlers."""

    session: AsyncSession
    bot: Any
    booking: Booking
    entry_id: int
    lease_until: datetime
    payload: dict[str, Any]
    skip_keys: set[Any]
    exclude_ids: list[int] | None

    @property
    def common_kwargs(self) -> dict[str, Any]:
        return {
            "outbox_id": self.entry_id,
            "skip_keys": self.skip_keys,
            "_already_claimed": True,
            "_claimed_lease": self.lease_until,
        }


EventHandler = Callable[[OutboxDispatchContext], Awaitable[None]]


async def _handle_booking_created(ctx: OutboxDispatchContext) -> None:
    await notify_booking_created(
        ctx.session,
        ctx.bot,
        ctx.booking,
        client_telegram_id=ctx.payload.get("client_telegram_id"),
        sync_cards=bool(ctx.payload.get("sync_cards", False)),
        exclude_ids=ctx.exclude_ids,
        dedup_sent=True,
        **ctx.common_kwargs,
    )


async def _handle_manual_booking_created(ctx: OutboxDispatchContext) -> None:
    await notify_manual_booking_created(
        ctx.session,
        ctx.bot,
        ctx.booking,
        actor_admin_id=ctx.payload.get("actor_admin_id"),
        dedup_sent=True,
        **ctx.common_kwargs,
    )


async def _handle_booking_confirmed(ctx: OutboxDispatchContext) -> None:
    await notify_booking_confirmed(
        ctx.session,
        ctx.bot,
        ctx.booking,
        sync_cards=bool(ctx.payload.get("sync_cards", False)),
        **ctx.common_kwargs,
    )


async def _handle_booking_cancelled(ctx: OutboxDispatchContext) -> None:
    await notify_booking_cancelled(
        ctx.session,
        ctx.bot,
        ctx.booking,
        actor_role=ctx.payload.get("actor_role", "client"),
        alert_admins=bool(ctx.payload.get("alert_admins", True)),
        alert_client=bool(ctx.payload.get("alert_client", True)),
        sync_cards=bool(ctx.payload.get("sync_cards", False)),
        **ctx.common_kwargs,
    )


async def _handle_booking_reassigned(ctx: OutboxDispatchContext) -> None:
    await notify_booking_reassigned(
        ctx.session,
        ctx.bot,
        ctx.booking,
        sync_cards=bool(ctx.payload.get("sync_cards", True)),
        dedup_sent=True,
        **ctx.common_kwargs,
    )


async def _handle_booking_completed(ctx: OutboxDispatchContext) -> None:
    await notify_booking_completed(
        ctx.session,
        ctx.bot,
        ctx.booking,
        sync_cards=bool(ctx.payload.get("sync_cards", True)),
        **ctx.common_kwargs,
    )


async def _handle_booking_claimed(ctx: OutboxDispatchContext) -> None:
    await notify_master_claimed(
        ctx.session,
        ctx.bot,
        ctx.booking,
        claimer_telegram_id=int(ctx.payload.get("claimer_telegram_id") or 0),
        sync_cards=bool(ctx.payload.get("sync_cards", True)),
        dedup_sent=True,
        **ctx.common_kwargs,
    )


async def _handle_booking_declined(ctx: OutboxDispatchContext) -> None:
    await notify_master_declined(
        ctx.session,
        ctx.bot,
        ctx.booking,
        flow_status=str(ctx.payload.get("flow_status") or ""),
        master_name=str(ctx.payload.get("master_name") or "Мастер"),
        sync_cards=bool(ctx.payload.get("sync_cards", True)),
        dedup_sent=True,
        **ctx.common_kwargs,
    )


async def _handle_client_accepted_any_master(ctx: OutboxDispatchContext) -> None:
    await notify_client_accepted_any_master(
        ctx.session,
        ctx.bot,
        ctx.booking,
        exclude_ids=ctx.exclude_ids,
        sync_cards=bool(ctx.payload.get("sync_cards", True)),
        dedup_sent=True,
        **ctx.common_kwargs,
    )


async def _handle_booking_awaiting_broadcast(ctx: OutboxDispatchContext) -> None:
    await notify_booking_awaiting_broadcast(
        ctx.session,
        ctx.bot,
        ctx.booking,
        exclude_ids=ctx.exclude_ids,
        sync_cards=bool(ctx.payload.get("sync_cards", True)),
        dedup_sent=True,
        **ctx.common_kwargs,
    )


async def _handle_booking_auto_assigned(ctx: OutboxDispatchContext) -> None:
    await notify_booking_auto_assigned(
        ctx.session,
        ctx.bot,
        ctx.booking,
        client_telegram_id=ctx.payload.get("client_telegram_id"),
        master_name=ctx.payload.get("master_name"),
        sync_cards=bool(ctx.payload.get("sync_cards", True)),
        dedup_sent=True,
        **ctx.common_kwargs,
    )


async def _handle_booking_expired_cancelled(ctx: OutboxDispatchContext) -> None:
    await notify_booking_expired_cancelled(
        ctx.session,
        ctx.bot,
        ctx.booking,
        sync_cards=bool(ctx.payload.get("sync_cards", True)),
        dedup_sent=True,
        **ctx.common_kwargs,
    )


_EVENT_HANDLERS: dict[str, EventHandler] = {
    "booking_created": _handle_booking_created,
    "manual_booking_created": _handle_manual_booking_created,
    "booking_confirmed": _handle_booking_confirmed,
    "booking_cancelled": _handle_booking_cancelled,
    "booking_reassigned": _handle_booking_reassigned,
    "booking_completed": _handle_booking_completed,
    "booking_claimed": _handle_booking_claimed,
    "booking_declined": _handle_booking_declined,
    "client_accepted_any_master": _handle_client_accepted_any_master,
    "booking_awaiting_broadcast": _handle_booking_awaiting_broadcast,
    "booking_auto_assigned": _handle_booking_auto_assigned,
    "booking_expired_cancelled": _handle_booking_expired_cancelled,
}


async def _load_outbox_entry(session: AsyncSession, entry_id: int) -> NotificationOutbox | None:
    return (
        await session.execute(
            select(NotificationOutbox)
            .where(NotificationOutbox.id == entry_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _load_booking_for_outbox(session: AsyncSession, booking_id: int) -> Booking | None:
    return (
        await session.execute(
            select(Booking)
            .options(
                selectinload(Booking.client_user),
                selectinload(Booking.master),
                selectinload(Booking.service),
            )
            .where(Booking.id == booking_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _process_outbox_entry(
    session: AsyncSession,
    bot: Any,
    entry_id: int,
    lease_until: datetime,
) -> int:
    entry = await _load_outbox_entry(session, entry_id)
    if entry is None:
        return 0

    booking = await _load_booking_for_outbox(session, entry.booking_id)
    if booking is None:
        await mark_outbox_terminal(
            session,
            entry_id,
            status="failed",
            last_error="Booking record not found",
            expected_lease=lease_until,
        )
        return 0

    payload, valid_payload = parse_outbox_payload(entry.payload_json)
    if not valid_payload:
        await mark_outbox_terminal(
            session,
            entry_id,
            status="failed",
            last_error="Invalid outbox payload_json structure",
            expected_lease=lease_until,
        )
        return 1

    snapshot = BookingStalenessSnapshot.from_booking(booking)
    if is_booking_event_stale(entry.event_type, payload, snapshot):
        await mark_outbox_terminal(
            session,
            entry_id,
            status="skipped",
            last_error=(
                f"Superseded: booking status is '{booking.status}', master_id={booking.master_id}"
            ),
            expected_lease=lease_until,
        )
        return 1

    handled_list, _ = extract_str_list(payload, "handled_keys")
    handler = _EVENT_HANDLERS.get(entry.event_type)
    if handler is None:
        await mark_outbox_terminal(
            session,
            entry_id,
            status="failed",
            last_error=f"Unknown event_type: {entry.event_type}",
            expected_lease=lease_until,
        )
        return 1

    ctx = OutboxDispatchContext(
        session=session,
        bot=bot,
        booking=booking,
        entry_id=entry_id,
        lease_until=lease_until,
        payload=payload,
        skip_keys=set(handled_list),
        exclude_ids=extract_int_list(payload, "exclude_ids"),
    )
    await handler(ctx)
    return 1


async def _release_failed_outbox_entry(
    session: AsyncSession,
    entry_id: int,
    lease_until: datetime | None,
    err: Exception,
) -> None:
    try:
        if session.in_transaction():
            await session.rollback()
    except Exception as rollback_err:
        logger.warning(f"Could not roll back failed outbox entry #{entry_id}: {rollback_err}")
    if lease_until is not None:
        try:
            await sync_outbox_delivery_outcome(
                session,
                None,
                "",
                OutboxDeliveryOutcome(errors=[f"worker:{err}"], expected_lease=lease_until),
                outbox_id=entry_id,
            )
        except Exception as sync_err:
            logger.warning(f"Could not release failed outbox entry #{entry_id}: {sync_err}")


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
            processed += await _process_outbox_entry(session, bot, entry_id, lease_until)
        except Exception as err:
            logger.error(f"Outbox entry #{entry_id} failed unexpectedly: {err}", exc_info=True)
            await _release_failed_outbox_entry(session, entry_id, lease_until, err)
    return processed
