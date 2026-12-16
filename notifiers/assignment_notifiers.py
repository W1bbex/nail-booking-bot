import logging
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_service import get_booking_with_relations
from core.models import Booking
from notifiers.delivery_engine import (
    DeliveryContext,
    parse_declined_ids,
    resolve_notifier_hook,
    run_outbox_notification,
)
from ui.dashboards import (
    client_master_declined_message,
    notification_booking_cancelled,
    notification_booking_confirmed,
)
from ui.keyboards import client_reassign_choice_keyboard
from ui.notifications import (
    admin_all_declined_message,
    admin_auto_assigned_message,
    admin_expired_cancelled_message,
    admin_master_claimed_message,
    admin_master_declined_message,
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

    async def _deliver(ctx: DeliveryContext) -> None:
        b = ctx.booking
        if sync_cards:
            await ctx.sync_cards()
        await ctx.broadcast_masters(
            exclude_ids=parse_declined_ids(b, exclude_ids),
            dedup_sent=dedup_sent,
        )

    await run_outbox_notification(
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

    async def _deliver(ctx: DeliveryContext) -> None:
        b = ctx.booking
        render_confirmed = resolve_notifier_hook(
            "notification_booking_confirmed", notification_booking_confirmed
        )
        await ctx.notify_client(render_confirmed(b), positional=True)
        await ctx.notify_admins(
            admin_master_claimed_message(b),
            exclude_telegram_id=claimer_telegram_id or None,
            positional=True,
            dedup_sent=dedup_sent,
        )
        if sync_cards:
            await ctx.sync_cards()

    await run_outbox_notification(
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

    async def _deliver(ctx: DeliveryContext) -> None:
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
                exclude_ids=parse_declined_ids(b),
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

    await run_outbox_notification(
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

    async def _deliver(ctx: DeliveryContext) -> None:
        b = ctx.booking
        if sync_cards:
            await ctx.sync_cards()
        await ctx.broadcast_masters(
            exclude_ids=parse_declined_ids(b, exclude_ids),
            free_masters=free_masters,
            log_level=logging.ERROR,
            dedup_sent=dedup_sent,
        )

    await run_outbox_notification(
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

    async def _deliver(ctx: DeliveryContext) -> None:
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
        render_confirmed = resolve_notifier_hook(
            "notification_booking_confirmed", notification_booking_confirmed
        )
        await ctx.notify_master(is_auto=True, dedup_sent=dedup_sent, log_level=logging.ERROR)
        await ctx.notify_client(
            render_confirmed(b),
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

    await run_outbox_notification(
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

    async def _deliver(ctx: DeliveryContext) -> None:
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

    await run_outbox_notification(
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


_ExpiredDispatcher = Callable[
    [AsyncSession, Any, Booking, Dict[str, Any], Optional[int]],
    Awaitable[None],
]


async def _dispatch_expired_awaiting(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    payload: Dict[str, Any],
    outbox_id: Optional[int],
) -> None:
    await notify_booking_awaiting_broadcast(
        session,
        bot,
        booking,
        free_masters=payload.get("other_free"),
        exclude_ids=payload.get("exclude_ids"),
        outbox_id=outbox_id,
    )


async def _dispatch_expired_auto_assigned(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    payload: Dict[str, Any],
    outbox_id: Optional[int],
) -> None:
    await notify_booking_auto_assigned(
        session,
        bot,
        booking,
        best_master=payload.get("best_master"),
        master_name=payload.get("master_name"),
        client_telegram_id=payload.get("client_telegram_id"),
        outbox_id=outbox_id,
    )


async def _dispatch_expired_cancelled(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    _payload: Dict[str, Any],
    outbox_id: Optional[int],
) -> None:
    await notify_booking_expired_cancelled(
        session,
        bot,
        booking,
        outbox_id=outbox_id,
    )


_EXPIRED_DISPATCHERS: Dict[str, _ExpiredDispatcher] = {
    "booking_awaiting_broadcast": _dispatch_expired_awaiting,
    "booking_auto_assigned": _dispatch_expired_auto_assigned,
    "booking_expired_cancelled": _dispatch_expired_cancelled,
}


async def dispatch_expired_booking_notifications(
    session: AsyncSession,
    bot: Any,
    notifications_to_send: List[Tuple[str, Dict[str, Any]]],
) -> None:
    """Dispatch notifications scheduled by expired booking watchdog sweeps."""
    if not bot or not notifications_to_send:
        return

    for action_type, payload in notifications_to_send:
        dispatcher = _EXPIRED_DISPATCHERS.get(action_type)
        if dispatcher is None:
            continue
        booking_id = payload["booking_id"]
        outbox_id = payload.get("outbox_id")
        booking = await get_booking_with_relations(session, booking_id, refresh=True)
        if not booking:
            continue
        await dispatcher(session, bot, booking, payload, outbox_id)
