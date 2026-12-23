from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_service import get_booking_with_relations
from core.logger import setup_logger
from core.models import Booking, NotificationOutbox
from notifiers.card_sync import sync_booking_messages
from notifiers.outbox_staleness import (
    BookingStalenessSnapshot,
    extract_str_list,
    is_booking_event_stale,
    parse_outbox_payload,
)
from notifiers.outbox_store import (
    OutboxDeliveryOutcome,
    claim_outbox_lease_if_needed,
    mark_outbox_terminal,
    sync_outbox_delivery_outcome,
)
from notifiers.telegram_transport import (
    broadcast_to_free_masters,
    notify_admins,
    notify_assigned_master,
    notify_client_message,
)

logger = setup_logger("booking_notifier")
# Keep total delivery attempt strictly shorter than OUTBOX_LEASE_SECONDS (90s)
OUTBOX_DELIVERY_TIMEOUT_SECONDS = 60.0


def parse_declined_ids(booking: Booking, exclude_ids: list[int] | None = None) -> list[int]:
    """Return explicit exclude_ids or integer master IDs parsed from booking.declined_master_ids."""
    if exclude_ids is not None:
        return list(exclude_ids)
    return [int(x) for x in (booking.declined_master_ids or "").split(",") if x.strip().isdigit()]


def init_delivery_tracking(skip_keys: set[Any] | None) -> tuple[set[Any], set[str]]:
    """Initialize skip_keys and string handled_keys sets for idempotent notification delivery."""
    effective_skip: set[Any] = set(skip_keys or ())
    handled_keys: set[str] = {k for k in effective_skip if isinstance(k, str)}
    return effective_skip, handled_keys


@dataclass(slots=True)
class DeliveryContext:
    """Per-notification delivery state with lease/staleness checks before each Telegram call."""

    session: AsyncSession
    bot: Any
    booking: Booking
    skip_keys: set[Any]
    handled_keys: set[str]
    stale_guard: Callable[[], Awaitable[bool]] | None = None
    aborted_stale: bool = False
    errors: list[str] = field(default_factory=list)
    permanent_errors: list[str] = field(default_factory=list)
    retry_delays: list[int] = field(default_factory=list)

    @property
    def tracking_kwargs(self) -> dict[str, Any]:
        return {
            "skip_keys": self.skip_keys,
            "handled_keys": self.handled_keys,
            "permanent_errors": self.permanent_errors,
            "retry_delays": self.retry_delays,
        }

    async def _is_aborted_stale(self) -> bool:
        if self.aborted_stale:
            return True
        if self.stale_guard is not None and await self.stale_guard():
            self.aborted_stale = True
            return True
        return False

    async def sync_cards(self) -> None:
        if await self._is_aborted_stale():
            return
        self.errors.extend(
            await sync_booking_messages(
                self.session,
                self.bot,
                self.booking.id,
                **self.tracking_kwargs,
            )
        )

    async def notify_admins(self, text: str, **kwargs: Any) -> None:
        if await self._is_aborted_stale():
            return
        self.errors.extend(
            await notify_admins(
                self.bot,
                text,
                booking_id=self.booking.id,
                **self.tracking_kwargs,
                **kwargs,
            )
        )

    async def notify_client(self, text: str, **kwargs: Any) -> None:
        if await self._is_aborted_stale():
            return
        self.errors.extend(
            await notify_client_message(
                self.bot,
                self.booking,
                text,
                **self.tracking_kwargs,
                **kwargs,
            )
        )

    async def notify_master(self, *, is_auto: bool = False, **kwargs: Any) -> None:
        if await self._is_aborted_stale():
            return
        self.errors.extend(
            await notify_assigned_master(
                self.session,
                self.bot,
                self.booking,
                is_auto=is_auto,
                **self.tracking_kwargs,
                **kwargs,
            )
        )

    async def broadcast_masters(self, **kwargs: Any) -> None:
        if await self._is_aborted_stale():
            return
        self.errors.extend(
            await broadcast_to_free_masters(
                self.session,
                self.bot,
                self.booking,
                **self.tracking_kwargs,
                **kwargs,
            )
        )


def _outbox_lease_matches(entry: NotificationOutbox, effective_lease: datetime | None) -> bool:
    if effective_lease is None:
        return True
    exp_lease = effective_lease.replace(tzinfo=None)
    cur_lease = entry.next_attempt_at.replace(tzinfo=None) if entry.next_attempt_at is not None else None
    return entry.status == "processing" and cur_lease == exp_lease


async def _load_active_outbox_state(
    session: AsyncSession,
    booking_id: int,
    outbox_id: int,
    effective_lease: datetime | None,
    effective_skip: set[Any],
    handled_keys: set[str],
) -> Booking | None:
    entry = (
        await session.execute(
            select(NotificationOutbox)
            .where(NotificationOutbox.id == outbox_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if entry is None or entry.status in ("sent", "skipped", "failed"):
        return None
    if not _outbox_lease_matches(entry, effective_lease):
        return None

    fresh = await get_booking_with_relations(session, booking_id, refresh=True)
    if fresh is None:
        await mark_outbox_terminal(
            session,
            outbox_id,
            status="failed",
            last_error="Booking record not found",
            expected_lease=effective_lease,
        )
        return None

    payload, _ = parse_outbox_payload(entry.payload_json)
    handled_list, _ = extract_str_list(payload, "handled_keys")
    for key in handled_list:
        effective_skip.add(key)
        handled_keys.add(key)

    snapshot = BookingStalenessSnapshot.from_booking(fresh)
    if is_booking_event_stale(entry.event_type, payload, snapshot):
        await mark_outbox_terminal(
            session,
            outbox_id,
            status="skipped",
            last_error=(
                f"Superseded: booking status is '{fresh.status}', master_id={fresh.master_id}"
            ),
            expected_lease=effective_lease,
        )
        return None
    return fresh


async def _sync_delivery_result(
    session: AsyncSession,
    booking_id: int,
    event_type: str,
    outbox_id: int | None,
    effective_lease: datetime | None,
    ctx: DeliveryContext,
) -> None:
    outcome = OutboxDeliveryOutcome(
        errors=ctx.errors,
        handled_keys=ctx.handled_keys,
        permanent_errors=ctx.permanent_errors,
        retry_after=max(ctx.retry_delays) if ctx.retry_delays else None,
        expected_lease=effective_lease,
    )
    synced = await sync_outbox_delivery_outcome(
        session,
        booking_id,
        event_type,
        outcome,
        outbox_id=outbox_id,
    )
    if not synced and session.in_transaction():
        try:
            await session.commit()
        except SQLAlchemyError as db_err:
            await session.rollback()
            logger.warning(f"Failed to commit notification side effects for booking #{booking_id}: {db_err}")


async def _prepare_delivery_target(
    session: AsyncSession,
    booking: Booking,
    outbox_id: int | None,
    skip_keys: set[Any] | None,
    already_claimed: bool,
    claimed_lease: datetime | None,
) -> tuple[Booking, datetime | None, set[Any], set[str]] | None:
    effective_lease = claimed_lease
    if outbox_id is not None and not already_claimed and claimed_lease is None:
        claimed, effective_lease = await claim_outbox_lease_if_needed(session, outbox_id, False)
        if not claimed:
            return None
    effective_skip, handled_keys = init_delivery_tracking(skip_keys)
    effective_booking = booking
    if outbox_id is not None:
        fresh_loaded = await _load_active_outbox_state(
            session, booking.id, outbox_id, effective_lease, effective_skip, handled_keys
        )
        if fresh_loaded is None:
            return None
        effective_booking = fresh_loaded
    return effective_booking, effective_lease, effective_skip, handled_keys


async def run_outbox_notification(
    session: AsyncSession,
    bot: Any,
    booking: Booking | None,
    event_type: str,
    deliver: Callable[[DeliveryContext], Awaitable[None]],
    *,
    outbox_id: int | None,
    skip_keys: set[Any] | None,
    already_claimed: bool,
    claimed_lease: datetime | None = None,
    error_label: str,
    error_level: int = logging.WARNING,
) -> None:
    """Execute one outbox-tracked or best-effort notification delivery with lease/staleness guards."""
    if not bot or not booking:
        return
    prepared = await _prepare_delivery_target(
        session, booking, outbox_id, skip_keys, already_claimed, claimed_lease
    )
    if prepared is None:
        return
    effective_booking, effective_lease, effective_skip, handled_keys = prepared
    effective_booking_id = int(effective_booking.id)

    async def _stale_guard() -> bool:
        if outbox_id is None:
            return False
        return (
            await _load_active_outbox_state(
                session, effective_booking_id, outbox_id, effective_lease, effective_skip, handled_keys
            )
        ) is None

    ctx = DeliveryContext(
        session=session,
        bot=bot,
        booking=effective_booking,
        skip_keys=effective_skip,
        handled_keys=handled_keys,
        stale_guard=_stale_guard if outbox_id is not None else None,
    )
    try:
        await asyncio.wait_for(deliver(ctx), timeout=OUTBOX_DELIVERY_TIMEOUT_SECONDS)
    except TimeoutError:
        ctx.errors.append(f"timeout:delivery exceeded {OUTBOX_DELIVERY_TIMEOUT_SECONDS}s")
        logger.log(
            error_level,
            f"{error_label}: delivery timed out after {OUTBOX_DELIVERY_TIMEOUT_SECONDS}s",
        )
    except Exception as err:
        ctx.errors.append(f"unexpected:{err}")
        logger.log(error_level, f"{error_label}: {err}", exc_info=(error_level >= logging.ERROR))

    if ctx.aborted_stale:
        return
    await _sync_delivery_result(
        session, effective_booking_id, event_type, outbox_id, effective_lease, ctx
    )
