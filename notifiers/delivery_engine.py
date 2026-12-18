import logging
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple, TypeVar, cast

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
_T = TypeVar("_T")


def resolve_notifier_hook(name: str, default: _T) -> _T:
    """Resolve optional test monkeypatches installed on the notifiers.booking_notifier facade."""
    facade = sys.modules.get("notifiers.booking_notifier")
    if facade is not None:
        return cast(_T, getattr(facade, name, default))
    return default


def parse_declined_ids(booking: Booking, exclude_ids: Optional[List[int]] = None) -> List[int]:
    """Return explicit exclude_ids or integer master IDs parsed from booking.declined_master_ids."""
    if exclude_ids is not None:
        return list(exclude_ids)
    return [int(x) for x in (booking.declined_master_ids or "").split(",") if x.strip().isdigit()]


def init_delivery_tracking(skip_keys: Optional[Set[Any]]) -> Tuple[Set[Any], Set[str]]:
    """Initialize skip_keys and string handled_keys sets for idempotent notification delivery."""
    effective_skip: Set[Any] = set(skip_keys or ())
    handled_keys: Set[str] = {k for k in effective_skip if isinstance(k, str)}
    return effective_skip, handled_keys


@dataclass
class DeliveryContext:
    """Per-notification delivery state with lease/staleness checks before each Telegram call."""

    session: AsyncSession
    bot: Any
    booking: Booking
    skip_keys: Set[Any]
    handled_keys: Set[str]
    stale_guard: Optional[Callable[[], Awaitable[bool]]] = None
    aborted_stale: bool = False
    errors: List[str] = field(default_factory=list)
    permanent_errors: List[str] = field(default_factory=list)
    retry_delays: List[int] = field(default_factory=list)

    @property
    def tracking_kwargs(self) -> Dict[str, Any]:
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
        sync_fn = resolve_notifier_hook("sync_booking_messages", sync_booking_messages)
        self.errors.extend(
            await sync_fn(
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


def _outbox_lease_matches(entry: NotificationOutbox, effective_lease: Optional[datetime]) -> bool:
    if effective_lease is None:
        return True
    exp_lease = effective_lease.replace(tzinfo=None)
    cur_lease = entry.next_attempt_at.replace(tzinfo=None) if entry.next_attempt_at is not None else None
    return entry.status == "processing" and cur_lease == exp_lease


async def _load_active_outbox_state(
    session: AsyncSession,
    booking_id: int,
    outbox_id: int,
    effective_lease: Optional[datetime],
    effective_skip: Set[Any],
    handled_keys: Set[str],
) -> Optional[Booking]:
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


async def run_outbox_notification(
    session: AsyncSession,
    bot: Any,
    booking: Optional[Booking],
    event_type: str,
    deliver: Callable[[DeliveryContext], Awaitable[None]],
    *,
    outbox_id: Optional[int],
    skip_keys: Optional[Set[Any]],
    already_claimed: bool,
    claimed_lease: Optional[datetime] = None,
    error_label: str,
    error_level: int = logging.WARNING,
) -> None:
    """Execute one outbox-tracked or best-effort notification delivery with lease/staleness guards."""
    if not bot or not booking:
        return

    effective_lease = claimed_lease
    if outbox_id is not None and not already_claimed and claimed_lease is None:
        claimed, effective_lease = await claim_outbox_lease_if_needed(session, outbox_id, False)
        if not claimed:
            return

    effective_skip, handled_keys = init_delivery_tracking(skip_keys)
    effective_booking = booking
    if outbox_id is not None:
        fresh_loaded = await _load_active_outbox_state(
            session,
            booking.id,
            outbox_id,
            effective_lease,
            effective_skip,
            handled_keys,
        )
        if fresh_loaded is None:
            return
        effective_booking = fresh_loaded

    async def _stale_guard() -> bool:
        if outbox_id is None:
            return False
        return (
            await _load_active_outbox_state(
                session,
                booking.id,
                outbox_id,
                effective_lease,
                effective_skip,
                handled_keys,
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
        await deliver(ctx)
    except Exception as err:
        ctx.errors.append(f"unexpected:{err}")
        logger.log(error_level, f"{error_label}: {err}", exc_info=(error_level >= logging.ERROR))

    if ctx.aborted_stale:
        return

    outcome = OutboxDeliveryOutcome(
        errors=ctx.errors,
        handled_keys=ctx.handled_keys,
        permanent_errors=ctx.permanent_errors,
        retry_after=max(ctx.retry_delays) if ctx.retry_delays else None,
        expected_lease=effective_lease,
    )
    synced = await sync_outbox_delivery_outcome(
        session,
        effective_booking.id,
        event_type,
        outcome,
        outbox_id=outbox_id,
    )
    if not synced and session.in_transaction():
        try:
            await session.commit()
        except SQLAlchemyError as db_err:
            await session.rollback()
            logger.warning(f"Failed to commit notification side effects for booking #{effective_booking.id}: {db_err}")
