from datetime import datetime
from typing import Any, List, Optional, Set

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from core.models import Booking
from notifiers.delivery_engine import DeliveryContext, resolve_notifier_hook, run_outbox_notification
from ui.dashboards import (
    notification_booking_cancelled,
    notification_booking_confirmed,
    notification_client_booking_created,
    notification_new_booking,
)
from ui.keyboards import admin_notification_keyboard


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

    async def _deliver(ctx: DeliveryContext) -> None:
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

    await run_outbox_notification(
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

    async def _deliver(ctx: DeliveryContext) -> None:
        b = ctx.booking
        if sync_cards:
            await ctx.sync_cards()
        if b.status == "confirmed":
            await ctx.notify_master(
                is_auto=False,
                dedup_sent=True,
                dedup_kinds=("master_card", "master_claim"),
            )
        render_confirmed = resolve_notifier_hook(
            "notification_booking_confirmed", notification_booking_confirmed
        )
        await ctx.notify_client(render_confirmed(b))

    await run_outbox_notification(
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

    async def _deliver(ctx: DeliveryContext) -> None:
        b = ctx.booking
        if sync_cards:
            await ctx.sync_cards()
        cancel_msg = notification_booking_cancelled(b, actor_role)
        if alert_admins:
            await ctx.notify_admins(cancel_msg)
        if alert_client:
            await ctx.notify_client(cancel_msg)

    await run_outbox_notification(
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

    async def _deliver(ctx: DeliveryContext) -> None:
        b = ctx.booking
        render_confirmed = resolve_notifier_hook(
            "notification_booking_confirmed", notification_booking_confirmed
        )
        await ctx.notify_admins(
            render_confirmed(b),
            exclude_telegram_id=actor_admin_id,
        )
        await ctx.notify_master(is_auto=False, dedup_sent=dedup_sent)

    await run_outbox_notification(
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

    async def _deliver(ctx: DeliveryContext) -> None:
        b = ctx.booking
        render_confirmed = resolve_notifier_hook(
            "notification_booking_confirmed", notification_booking_confirmed
        )
        await ctx.notify_master(is_auto=False, dedup_sent=False)
        await ctx.notify_client(render_confirmed(b), positional=True)
        if sync_cards:
            await ctx.sync_cards()

    await run_outbox_notification(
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

    async def _deliver(ctx: DeliveryContext) -> None:
        if sync_cards:
            await ctx.sync_cards()

    await run_outbox_notification(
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
