import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_service import get_booking_with_relations
from core.logger import setup_logger
from core.models import Booking, NotificationOutbox
from notifiers.outbox_store import (
    claim_outbox_lease_if_needed,
    extract_str_list,
    is_outbox_event_stale,
    mark_outbox_terminal,
    parse_outbox_payload,
    sync_outbox_delivery,
)
from notifiers.telegram_transport import (
    broadcast_to_free_masters,
    notify_admins,
    notify_assigned_master,
    notify_client_message,
    sync_booking_messages,
)
from ui.dashboards import (
    client_master_declined_message,
    notification_booking_cancelled,
    notification_booking_confirmed,
    notification_client_booking_created,
    notification_new_booking,
)
from ui.keyboards import admin_notification_keyboard, client_reassign_choice_keyboard
from ui.notifications import (
    admin_all_declined_message,
    admin_auto_assigned_message,
    admin_expired_cancelled_message,
    admin_master_claimed_message,
    admin_master_declined_message,
)

logger = setup_logger("booking_notifier")


def _parse_declined_ids(booking: Booking, exclude_ids: Optional[List[int]] = None) -> List[int]:
    if exclude_ids is not None:
        return list(exclude_ids)
    return [int(x) for x in (booking.declined_master_ids or "").split(",") if x.strip().isdigit()]


def _init_delivery_tracking(
    skip_keys: Optional[Set[Any]],
) -> Tuple[Set[Any], Set[str]]:
    effective_skip: Set[Any] = set(skip_keys or ())
    handled_keys: Set[str] = {k for k in effective_skip if isinstance(k, str)}
    return effective_skip, handled_keys


@dataclass
class _DeliveryContext:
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


async def _run_outbox_notification(
    session: AsyncSession,
    bot: Any,
    booking: Optional[Booking],
    event_type: str,
    deliver: Callable[[_DeliveryContext], Awaitable[None]],
    *,
    outbox_id: Optional[int],
    skip_keys: Optional[Set[Any]],
    already_claimed: bool,
    claimed_lease: Optional[datetime] = None,
    error_label: str,
    error_level: int = logging.WARNING,
) -> None:
    if not bot or not booking:
        return
    effective_lease = claimed_lease
    if outbox_id is not None and not already_claimed and claimed_lease is None:
        claimed, effective_lease = await claim_outbox_lease_if_needed(session, outbox_id, False)
        if not claimed:
            return

    effective_skip, handled_keys = _init_delivery_tracking(skip_keys)
    effective_booking = booking

    async def _load_active_outbox_state() -> Optional[Booking]:
        if outbox_id is None:
            return effective_booking
        entry = (
            await session.execute(
                select(NotificationOutbox)
                .where(NotificationOutbox.id == outbox_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if entry is None or entry.status in ("sent", "skipped", "failed"):
            return None
        if effective_lease is not None:
            exp_lease = effective_lease.replace(tzinfo=None)
            cur_lease = (
                entry.next_attempt_at.replace(tzinfo=None)
                if entry.next_attempt_at is not None
                else None
            )
            if entry.status != "processing" or cur_lease != exp_lease:
                return None
        fresh = await get_booking_with_relations(session, booking.id, refresh=True)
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
        if is_outbox_event_stale(
            entry.event_type,
            payload,
            fresh.status,
            booking_master_id=fresh.master_id,
            booking_confirmed_at=fresh.confirmed_at,
            booking_date=fresh.booking_date,
            booking_start_time=fresh.start_time,
            booking_declined_master_ids=fresh.declined_master_ids,
            booking_client_reassign_deadline=fresh.client_reassign_deadline,
            booking_assignment_deadline=fresh.assignment_deadline,
        ):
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

    if outbox_id is not None:
        fresh_loaded = await _load_active_outbox_state()
        if fresh_loaded is None:
            return
        effective_booking = fresh_loaded

    async def _stale_guard() -> bool:
        return (await _load_active_outbox_state()) is None

    ctx = _DeliveryContext(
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
    max_retry_after = max(ctx.retry_delays) if ctx.retry_delays else None
    synced = await sync_outbox_delivery(
        session,
        effective_booking.id,
        event_type,
        ctx.errors,
        outbox_id=outbox_id,
        handled_keys=ctx.handled_keys,
        permanent_errors=ctx.permanent_errors,
        retry_after=max_retry_after,
        expected_lease=effective_lease,
    )
    if not synced and session.in_transaction():
        try:
            await session.commit()
        except SQLAlchemyError as db_err:
            await session.rollback()
            logger.warning(f"Failed to commit notification side effects for booking #{effective_booking.id}: {db_err}")


async def notify_booking_created(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    client_telegram_id: Optional[int] = None,
    sync_cards: bool = False,
    exclude_ids: Optional[List[int]] = None,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
    _claimed_lease: Optional[datetime] = None,
) -> None:
    """Notify admins, target/free masters, and client about a newly created booking."""

    async def _deliver(ctx: _DeliveryContext) -> None:
        b = ctx.booking
        if sync_cards:
            await ctx.sync_cards()
        client_user_loaded = (
            "client_user" not in sa_inspect(b).unloaded and b.client_user is not None
        )
        effective_client_tg_id = (
            b.client_user.telegram_id
            if (client_user_loaded and b.client_user.telegram_id)
            else client_telegram_id
        )
        await ctx.notify_admins(
            notification_new_booking(b),
            reply_markup=admin_notification_keyboard(
                b.id,
                client_telegram_id=effective_client_tg_id,
            ),
            session=session,
            record_kind="admin_card",
            dedup_sent=dedup_sent,
        )
        if b.is_any_master:
            await ctx.broadcast_masters(exclude_ids=exclude_ids, dedup_sent=dedup_sent)
        else:
            await ctx.notify_master(is_auto=False, dedup_sent=dedup_sent)
        await ctx.notify_client(
            notification_client_booking_created(b),
            client_telegram_id=client_telegram_id,
        )

    await _run_outbox_notification(
        session,
        bot,
        booking,
        "booking_created",
        _deliver,
        outbox_id=outbox_id,
        skip_keys=skip_keys,
        already_claimed=_already_claimed,
        claimed_lease=_claimed_lease,
        error_label=f"Notification error for created booking #{booking.id}" if booking else "Notification error",
    )


async def notify_booking_confirmed(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    sync_cards: bool = True,
    outbox_id: Optional[int] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
    _claimed_lease: Optional[datetime] = None,
) -> None:
    """Sync tracked cards (if requested) and notify client about booking confirmation."""

    async def _deliver(ctx: _DeliveryContext) -> None:
        b = ctx.booking
        if sync_cards:
            await ctx.sync_cards()
        if b.status == "confirmed":
            await ctx.notify_master(
                is_auto=False,
                dedup_sent=True,
                dedup_kinds=("master_card", "master_claim"),
            )
        await ctx.notify_client(notification_booking_confirmed(b))

    await _run_outbox_notification(
        session,
        bot,
        booking,
        "booking_confirmed",
        _deliver,
        outbox_id=outbox_id,
        skip_keys=skip_keys,
        already_claimed=_already_claimed,
        claimed_lease=_claimed_lease,
        error_label=f"Confirmation notification error for booking #{booking.id}" if booking else "Confirmation notification error",
    )


async def notify_booking_cancelled(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    actor_role: str,
    alert_admins: bool = False,
    alert_client: bool = True,
    sync_cards: bool = True,
    outbox_id: Optional[int] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
    _claimed_lease: Optional[datetime] = None,
) -> None:
    """Sync tracked cards and alert admins/client about booking cancellation."""

    async def _deliver(ctx: _DeliveryContext) -> None:
        b = ctx.booking
        if sync_cards:
            await ctx.sync_cards()
        cancel_msg = notification_booking_cancelled(b, actor_role)
        if alert_admins:
            await ctx.notify_admins(cancel_msg)
        if alert_client:
            await ctx.notify_client(cancel_msg)

    await _run_outbox_notification(
        session,
        bot,
        booking,
        "booking_cancelled",
        _deliver,
        outbox_id=outbox_id,
        skip_keys=skip_keys,
        already_claimed=_already_claimed,
        claimed_lease=_claimed_lease,
        error_label=f"Cancellation notification error for booking #{booking.id}" if booking else "Cancellation notification error",
    )


async def notify_manual_booking_created(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    actor_admin_id: Optional[int] = None,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
    _claimed_lease: Optional[datetime] = None,
) -> None:
    """Notify peer admins and assigned master about an admin-created confirmed booking."""

    async def _deliver(ctx: _DeliveryContext) -> None:
        b = ctx.booking
        await ctx.notify_admins(
            notification_booking_confirmed(b),
            exclude_telegram_id=actor_admin_id,
        )
        await ctx.notify_master(is_auto=False, dedup_sent=dedup_sent)

    await _run_outbox_notification(
        session,
        bot,
        booking,
        "manual_booking_created",
        _deliver,
        outbox_id=outbox_id,
        skip_keys=skip_keys,
        already_claimed=_already_claimed,
        claimed_lease=_claimed_lease,
        error_label="Failed to send admin/master manual booking notification",
    )


async def notify_booking_reassigned(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
    _claimed_lease: Optional[datetime] = None,
) -> None:
    """Notify newly assigned master, client, and sync existing booking cards."""

    async def _deliver(ctx: _DeliveryContext) -> None:
        b = ctx.booking
        await ctx.notify_master(is_auto=False, dedup_sent=False)
        await ctx.notify_client(notification_booking_confirmed(b), positional=True)
        if sync_cards:
            await ctx.sync_cards()

    await _run_outbox_notification(
        session,
        bot,
        booking,
        "booking_reassigned",
        _deliver,
        outbox_id=outbox_id,
        skip_keys=skip_keys,
        already_claimed=_already_claimed,
        claimed_lease=_claimed_lease,
        error_label=f"Reassignment notification error for booking #{booking.id}" if booking else "Reassignment notification error",
    )


async def notify_booking_completed(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    sync_cards: bool = True,
    outbox_id: Optional[int] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
    _claimed_lease: Optional[datetime] = None,
) -> None:
    """Sync tracked booking cards when a booking is marked as completed."""

    async def _deliver(ctx: _DeliveryContext) -> None:
        if sync_cards:
            await ctx.sync_cards()

    await _run_outbox_notification(
        session,
        bot,
        booking,
        "booking_completed",
        _deliver,
        outbox_id=outbox_id,
        skip_keys=skip_keys,
        already_claimed=_already_claimed,
        claimed_lease=_claimed_lease,
        error_label=f"Completion card sync error for booking #{booking.id}" if booking else "Completion card sync error",
    )


async def notify_client_accepted_any_master(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    exclude_ids: Optional[List[int]] = None,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
    _claimed_lease: Optional[datetime] = None,
) -> None:
    """Sync cards and broadcast open booking to remaining free masters."""

    async def _deliver(ctx: _DeliveryContext) -> None:
        b = ctx.booking
        if sync_cards:
            await ctx.sync_cards()
        await ctx.broadcast_masters(
            exclude_ids=_parse_declined_ids(b, exclude_ids),
            dedup_sent=dedup_sent,
        )

    await _run_outbox_notification(
        session,
        bot,
        booking,
        "client_accepted_any_master",
        _deliver,
        outbox_id=outbox_id,
        skip_keys=skip_keys,
        already_claimed=_already_claimed,
        claimed_lease=_claimed_lease,
        error_label=f"Client-accept-any notification error for booking #{booking.id}" if booking else "Client-accept-any notification error",
    )


async def notify_master_claimed(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    claimer_telegram_id: int = 0,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
    _claimed_lease: Optional[datetime] = None,
) -> None:
    """Notify client and peer admins when a master claims a broadcast booking."""

    async def _deliver(ctx: _DeliveryContext) -> None:
        b = ctx.booking
        await ctx.notify_client(notification_booking_confirmed(b), positional=True)
        await ctx.notify_admins(
            admin_master_claimed_message(b),
            exclude_telegram_id=claimer_telegram_id or None,
            positional=True,
            dedup_sent=dedup_sent,
        )
        if sync_cards:
            await ctx.sync_cards()

    await _run_outbox_notification(
        session,
        bot,
        booking,
        "booking_claimed",
        _deliver,
        outbox_id=outbox_id,
        skip_keys=skip_keys,
        already_claimed=_already_claimed,
        claimed_lease=_claimed_lease,
        error_label=f"Master claim notification error for booking #{booking.id}" if booking else "Master claim notification error",
    )


async def notify_master_declined(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    flow_status: str,
    master_name: str,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
    _claimed_lease: Optional[datetime] = None,
) -> None:
    """Dispatch notifications for declined_specific, declined_any, and all_declined flows."""

    async def _deliver(ctx: _DeliveryContext) -> None:
        b = ctx.booking
        if flow_status == "declined_specific":
            await ctx.notify_client(
                client_master_declined_message(b, master_name),
                reply_markup=client_reassign_choice_keyboard(b.id),
            )
            await ctx.notify_admins(
                admin_master_declined_message(b, master_name),
                positional=True,
                dedup_sent=dedup_sent,
            )
        elif flow_status == "declined_any":
            await ctx.broadcast_masters(
                exclude_ids=_parse_declined_ids(b),
                dedup_sent=True,
            )
        elif flow_status == "all_declined":
            await ctx.notify_client(
                notification_booking_cancelled(b, "admin"),
                positional=True,
            )
            await ctx.notify_admins(
                admin_all_declined_message(b),
                positional=True,
                dedup_sent=dedup_sent,
            )
        if sync_cards:
            await ctx.sync_cards()

    await _run_outbox_notification(
        session,
        bot,
        booking,
        "booking_declined",
        _deliver,
        outbox_id=outbox_id,
        skip_keys=skip_keys,
        already_claimed=_already_claimed,
        claimed_lease=_claimed_lease,
        error_label=f"Master decline notification error for booking #{booking.id}" if booking else "Master decline notification error",
    )


async def notify_booking_awaiting_broadcast(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    free_masters: Optional[List[Any]] = None,
    exclude_ids: Optional[List[int]] = None,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
    _claimed_lease: Optional[datetime] = None,
) -> None:
    """Sync cards and broadcast an expired awaiting_client_choice booking to free masters."""

    async def _deliver(ctx: _DeliveryContext) -> None:
        b = ctx.booking
        if sync_cards:
            await ctx.sync_cards()
        await ctx.broadcast_masters(
            exclude_ids=_parse_declined_ids(b, exclude_ids),
            free_masters=free_masters,
            log_level=logging.ERROR,
            dedup_sent=dedup_sent,
        )

    await _run_outbox_notification(
        session,
        bot,
        booking,
        "booking_awaiting_broadcast",
        _deliver,
        outbox_id=outbox_id,
        skip_keys=skip_keys,
        already_claimed=_already_claimed,
        claimed_lease=_claimed_lease,
        error_label=f"Expired awaiting broadcast error for booking #{booking.id}" if booking else "Expired awaiting broadcast error",
        error_level=logging.ERROR,
    )


async def notify_booking_auto_assigned(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    best_master: Any = None,
    client_telegram_id: Optional[int] = None,
    master_name: Optional[str] = None,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
    _claimed_lease: Optional[datetime] = None,
) -> None:
    """Notify auto-assigned master, client, and admins upon assignment timeout."""

    async def _deliver(ctx: _DeliveryContext) -> None:
        b = ctx.booking
        if sync_cards:
            await ctx.sync_cards()
        if best_master is not None and b.master is None:
            b.master = best_master
        resolved_master = best_master or b.master
        resolved_master_name = (
            resolved_master.full_name
            if resolved_master is not None
            else (master_name or "Мастер")
        )
        await ctx.notify_master(is_auto=True, dedup_sent=dedup_sent, log_level=logging.ERROR)
        await ctx.notify_client(
            notification_booking_confirmed(b),
            client_telegram_id=client_telegram_id,
            positional=True,
            log_level=logging.ERROR,
        )
        await ctx.notify_admins(
            admin_auto_assigned_message(b, resolved_master_name),
            positional=True,
            log_level=logging.ERROR,
            dedup_sent=dedup_sent,
        )

    await _run_outbox_notification(
        session,
        bot,
        booking,
        "booking_auto_assigned",
        _deliver,
        outbox_id=outbox_id,
        skip_keys=skip_keys,
        already_claimed=_already_claimed,
        claimed_lease=_claimed_lease,
        error_label=f"Auto-assignment notification error for booking #{booking.id}" if booking else "Auto-assignment notification error",
        error_level=logging.ERROR,
    )


async def notify_booking_expired_cancelled(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
    _claimed_lease: Optional[datetime] = None,
) -> None:
    """Notify client and admins when an expired booking is cancelled."""

    async def _deliver(ctx: _DeliveryContext) -> None:
        b = ctx.booking
        if sync_cards:
            await ctx.sync_cards()
        await ctx.notify_client(
            notification_booking_cancelled(b, "admin"),
            positional=True,
            log_level=logging.ERROR,
        )
        await ctx.notify_admins(
            admin_expired_cancelled_message(b),
            positional=True,
            log_level=logging.ERROR,
            dedup_sent=dedup_sent,
        )

    await _run_outbox_notification(
        session,
        bot,
        booking,
        "booking_expired_cancelled",
        _deliver,
        outbox_id=outbox_id,
        skip_keys=skip_keys,
        already_claimed=_already_claimed,
        claimed_lease=_claimed_lease,
        error_label=f"Expired cancellation notification error for booking #{booking.id}" if booking else "Expired cancellation notification error",
        error_level=logging.ERROR,
    )


async def dispatch_expired_booking_notifications(
    session: AsyncSession,
    bot: Any,
    notifications_to_send: List[Tuple[str, Dict[str, Any]]],
) -> None:
    """Dispatch notifications scheduled by expired booking watchdog sweeps."""
    if not bot or not notifications_to_send:
        return

    for action_type, payload in notifications_to_send:
        booking_id = payload["booking_id"]
        outbox_id = payload.get("outbox_id")
        b = await get_booking_with_relations(session, booking_id, refresh=True)
        if not b:
            continue

        if action_type == "booking_awaiting_broadcast":
            await notify_booking_awaiting_broadcast(
                session,
                bot,
                b,
                free_masters=payload.get("other_free"),
                exclude_ids=payload.get("exclude_ids"),
                outbox_id=outbox_id,
            )
        elif action_type == "booking_auto_assigned":
            await notify_booking_auto_assigned(
                session,
                bot,
                b,
                best_master=payload.get("best_master"),
                master_name=payload.get("master_name"),
                client_telegram_id=payload.get("client_telegram_id"),
                outbox_id=outbox_id,
            )
        elif action_type == "booking_expired_cancelled":
            await notify_booking_expired_cancelled(
                session,
                bot,
                b,
                outbox_id=outbox_id,
            )
