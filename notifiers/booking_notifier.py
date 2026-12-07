import logging
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.logger import setup_logger
from core.models import Booking
from notifiers.outbox_store import claim_outbox_if_needed, sync_outbox_delivery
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
    skip_chats: Optional[Set[int]],
    skip_keys: Optional[Set[Any]],
) -> Tuple[Set[Any], Set[str]]:
    effective_skip: Set[Any] = set(skip_chats or ())
    if skip_keys:
        effective_skip |= skip_keys
    handled_keys: Set[str] = {k for k in effective_skip if isinstance(k, str)}
    return effective_skip, handled_keys


async def notify_booking_created(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    client_telegram_id: Optional[int] = None,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
) -> None:
    """Notify admins, target/free masters, and client about a newly created booking."""
    if not bot or not booking:
        return
    if not await claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    effective_skip, handled_keys = _init_delivery_tracking(skip_chats, skip_keys)
    client_user_loaded = "client_user" not in sa_inspect(booking).unloaded and booking.client_user is not None
    effective_client_tg_id = (
        booking.client_user.telegram_id
        if (client_user_loaded and booking.client_user.telegram_id)
        else client_telegram_id
    )
    try:
        errors.extend(
            await notify_admins(
                bot,
                notification_new_booking(booking),
                reply_markup=admin_notification_keyboard(
                    booking.id,
                    client_telegram_id=effective_client_tg_id,
                ),
                session=session,
                booking_id=booking.id,
                record_kind="admin_card",
                dedup_sent=dedup_sent,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
        if booking.is_any_master:
            errors.extend(
                await broadcast_to_free_masters(
                    session,
                    bot,
                    booking,
                    dedup_sent=dedup_sent,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
        else:
            errors.extend(
                await notify_assigned_master(
                    session,
                    bot,
                    booking,
                    is_auto=False,
                    dedup_sent=dedup_sent,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )

        errors.extend(
            await notify_client_message(
                bot,
                booking,
                notification_client_booking_created(booking),
                client_telegram_id=client_telegram_id,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Notification error for created booking #{booking.id}: {err}")
    await sync_outbox_delivery(
        session,
        booking.id,
        "booking_created",
        errors,
        outbox_id=outbox_id,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
    )


async def notify_booking_confirmed(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    sync_cards: bool = True,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
) -> None:
    """Sync tracked cards (if requested) and notify client about booking confirmation."""
    if not bot or not booking:
        return
    if not await claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    effective_skip, handled_keys = _init_delivery_tracking(skip_chats, skip_keys)
    permanent_errors: List[str] = []
    try:
        if sync_cards:
            errors.extend(
                await sync_booking_messages(
                    session,
                    bot,
                    booking.id,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
        errors.extend(
            await notify_client_message(
                bot,
                booking,
                notification_booking_confirmed(booking),
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Confirmation notification error for booking #{booking.id}: {err}")
    await sync_outbox_delivery(
        session,
        booking.id,
        "booking_confirmed",
        errors,
        outbox_id=outbox_id,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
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
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
) -> None:
    """Sync tracked cards and alert admins/client about booking cancellation."""
    if not bot or not booking:
        return
    if not await claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    effective_skip, handled_keys = _init_delivery_tracking(skip_chats, skip_keys)
    try:
        if sync_cards:
            errors.extend(
                await sync_booking_messages(
                    session,
                    bot,
                    booking.id,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
        cancel_msg = notification_booking_cancelled(booking, actor_role)
        if alert_admins:
            errors.extend(
                await notify_admins(
                    bot,
                    cancel_msg,
                    booking_id=booking.id,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
        if alert_client:
            errors.extend(
                await notify_client_message(
                    bot,
                    booking,
                    cancel_msg,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Cancellation notification error for booking #{booking.id}: {err}")
    await sync_outbox_delivery(
        session,
        booking.id,
        "booking_cancelled",
        errors,
        outbox_id=outbox_id,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
    )


async def notify_manual_booking_created(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    actor_admin_id: Optional[int] = None,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
) -> None:
    """Notify peer admins and assigned master about an admin-created confirmed booking."""
    if not bot or not booking:
        return
    if not await claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    effective_skip, handled_keys = _init_delivery_tracking(skip_chats, skip_keys)
    try:
        errors.extend(
            await notify_admins(
                bot,
                notification_booking_confirmed(booking),
                exclude_telegram_id=actor_admin_id,
                booking_id=booking.id,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
        errors.extend(
            await notify_assigned_master(
                session,
                bot,
                booking,
                is_auto=False,
                dedup_sent=dedup_sent,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Failed to send admin/master manual booking notification: {err}")
    await sync_outbox_delivery(
        session,
        booking.id,
        "manual_booking_created",
        errors,
        outbox_id=outbox_id,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
    )


async def notify_booking_reassigned(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
) -> None:
    """Notify newly assigned master, client, and sync existing booking cards."""
    if not bot or not booking:
        return
    if not await claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    effective_skip, handled_keys = _init_delivery_tracking(skip_chats, skip_keys)
    try:
        errors.extend(
            await notify_assigned_master(
                session,
                bot,
                booking,
                is_auto=False,
                dedup_sent=dedup_sent,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
        errors.extend(
            await notify_client_message(
                bot,
                booking,
                notification_booking_confirmed(booking),
                positional=True,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
        if sync_cards:
            errors.extend(
                await sync_booking_messages(
                    session,
                    bot,
                    booking.id,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Reassignment notification error for booking #{booking.id}: {err}")
    await sync_outbox_delivery(
        session,
        booking.id,
        "booking_reassigned",
        errors,
        outbox_id=outbox_id,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
    )


async def notify_booking_completed(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    sync_cards: bool = True,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
) -> None:
    """Sync tracked booking cards when a booking is marked as completed."""
    if not bot or not booking:
        return
    if not await claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    effective_skip, handled_keys = _init_delivery_tracking(skip_chats, skip_keys)
    permanent_errors: List[str] = []
    try:
        if sync_cards:
            errors.extend(
                await sync_booking_messages(
                    session,
                    bot,
                    booking.id,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Completion card sync error for booking #{booking.id}: {err}")
    await sync_outbox_delivery(
        session,
        booking.id,
        "booking_completed",
        errors,
        outbox_id=outbox_id,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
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
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
) -> None:
    """Sync cards and broadcast open booking to remaining free masters."""
    if not bot or not booking:
        return
    if not await claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    effective_skip, handled_keys = _init_delivery_tracking(skip_chats, skip_keys)
    try:
        if sync_cards:
            errors.extend(
                await sync_booking_messages(
                    session,
                    bot,
                    booking.id,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
        declined_ids = _parse_declined_ids(booking, exclude_ids)
        errors.extend(
            await broadcast_to_free_masters(
                session,
                bot,
                booking,
                exclude_ids=declined_ids,
                dedup_sent=dedup_sent,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Client-accept-any notification error for booking #{booking.id}: {err}")
    await sync_outbox_delivery(
        session,
        booking.id,
        "client_accepted_any_master",
        errors,
        outbox_id=outbox_id,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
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
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
) -> None:
    """Notify client and peer admins when a master claims a broadcast booking."""
    if not bot or not booking:
        return
    if not await claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    effective_skip, handled_keys = _init_delivery_tracking(skip_chats, skip_keys)
    try:
        errors.extend(
            await notify_client_message(
                bot,
                booking,
                notification_booking_confirmed(booking),
                positional=True,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
        errors.extend(
            await notify_admins(
                bot,
                admin_master_claimed_message(booking),
                exclude_telegram_id=claimer_telegram_id or None,
                booking_id=booking.id,
                positional=True,
                dedup_sent=dedup_sent,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
        if sync_cards:
            errors.extend(
                await sync_booking_messages(
                    session,
                    bot,
                    booking.id,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Master claim notification error for booking #{booking.id}: {err}")
    await sync_outbox_delivery(
        session,
        booking.id,
        "booking_claimed",
        errors,
        outbox_id=outbox_id,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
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
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
) -> None:
    """Dispatch notifications for declined_specific, declined_any, and all_declined flows."""
    if not bot or not booking:
        return
    if not await claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    effective_skip, handled_keys = _init_delivery_tracking(skip_chats, skip_keys)
    try:
        if flow_status == "declined_specific":
            errors.extend(
                await notify_client_message(
                    bot,
                    booking,
                    client_master_declined_message(booking, master_name),
                    reply_markup=client_reassign_choice_keyboard(booking.id),
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
            errors.extend(
                await notify_admins(
                    bot,
                    admin_master_declined_message(booking, master_name),
                    booking_id=booking.id,
                    positional=True,
                    dedup_sent=dedup_sent,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
        elif flow_status == "declined_any":
            errors.extend(
                await broadcast_to_free_masters(
                    session,
                    bot,
                    booking,
                    exclude_ids=_parse_declined_ids(booking),
                    dedup_sent=True,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
        elif flow_status == "all_declined":
            errors.extend(
                await notify_client_message(
                    bot,
                    booking,
                    notification_booking_cancelled(booking, "admin"),
                    positional=True,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
            errors.extend(
                await notify_admins(
                    bot,
                    admin_all_declined_message(booking),
                    booking_id=booking.id,
                    positional=True,
                    dedup_sent=dedup_sent,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )

        if sync_cards:
            errors.extend(
                await sync_booking_messages(
                    session,
                    bot,
                    booking.id,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.warning(f"Master decline notification error for booking #{booking.id}: {err}")
    await sync_outbox_delivery(
        session,
        booking.id,
        "booking_declined",
        errors,
        outbox_id=outbox_id,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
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
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
) -> None:
    """Sync cards and broadcast an expired awaiting_client_choice booking to free masters."""
    if not bot or not booking:
        return
    if not await claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    effective_skip, handled_keys = _init_delivery_tracking(skip_chats, skip_keys)
    try:
        if sync_cards:
            errors.extend(
                await sync_booking_messages(
                    session,
                    bot,
                    booking.id,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
        errors.extend(
            await broadcast_to_free_masters(
                session,
                bot,
                booking,
                exclude_ids=_parse_declined_ids(booking, exclude_ids),
                free_masters=free_masters,
                log_level=logging.ERROR,
                dedup_sent=dedup_sent,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.error(f"Expired awaiting broadcast error for booking #{booking.id}: {err}", exc_info=True)
    await sync_outbox_delivery(
        session,
        booking.id,
        "booking_awaiting_broadcast",
        errors,
        outbox_id=outbox_id,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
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
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
) -> None:
    """Notify auto-assigned master, client, and admins upon assignment timeout."""
    if not bot or not booking:
        return
    if not await claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    effective_skip, handled_keys = _init_delivery_tracking(skip_chats, skip_keys)
    try:
        if sync_cards:
            errors.extend(
                await sync_booking_messages(
                    session,
                    bot,
                    booking.id,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
        if best_master is not None and booking.master is None:
            booking.master = best_master
        resolved_master = best_master or booking.master
        resolved_master_name = (
            resolved_master.full_name
            if resolved_master is not None
            else (master_name or "Мастер")
        )
        errors.extend(
            await notify_assigned_master(
                session,
                bot,
                booking,
                is_auto=True,
                dedup_sent=dedup_sent,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
                log_level=logging.ERROR,
            )
        )
        errors.extend(
            await notify_client_message(
                bot,
                booking,
                notification_booking_confirmed(booking),
                client_telegram_id=client_telegram_id,
                positional=True,
                log_level=logging.ERROR,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
        errors.extend(
            await notify_admins(
                bot,
                admin_auto_assigned_message(booking, resolved_master_name),
                booking_id=booking.id,
                positional=True,
                log_level=logging.ERROR,
                dedup_sent=dedup_sent,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.error(f"Auto-assignment notification error for booking #{booking.id}: {err}", exc_info=True)
    await sync_outbox_delivery(
        session,
        booking.id,
        "booking_auto_assigned",
        errors,
        outbox_id=outbox_id,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
    )


async def notify_booking_expired_cancelled(
    session: AsyncSession,
    bot: Any,
    booking: Booking,
    *,
    sync_cards: bool = True,
    dedup_sent: bool = False,
    outbox_id: Optional[int] = None,
    skip_chats: Optional[Set[int]] = None,
    skip_keys: Optional[Set[Any]] = None,
    _already_claimed: bool = False,
) -> None:
    """Notify client and admins when an expired booking is cancelled."""
    if not bot or not booking:
        return
    if not await claim_outbox_if_needed(session, outbox_id, _already_claimed):
        return
    errors: List[str] = []
    permanent_errors: List[str] = []
    effective_skip, handled_keys = _init_delivery_tracking(skip_chats, skip_keys)
    try:
        if sync_cards:
            errors.extend(
                await sync_booking_messages(
                    session,
                    bot,
                    booking.id,
                    skip_keys=effective_skip,
                    handled_keys=handled_keys,
                    permanent_errors=permanent_errors,
                )
            )
        errors.extend(
            await notify_client_message(
                bot,
                booking,
                notification_booking_cancelled(booking, "admin"),
                positional=True,
                log_level=logging.ERROR,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
        errors.extend(
            await notify_admins(
                bot,
                admin_expired_cancelled_message(booking),
                booking_id=booking.id,
                positional=True,
                log_level=logging.ERROR,
                dedup_sent=dedup_sent,
                skip_keys=effective_skip,
                handled_keys=handled_keys,
                permanent_errors=permanent_errors,
            )
        )
    except Exception as err:
        errors.append(f"unexpected:{err}")
        logger.error(f"Expired cancellation notification error for booking #{booking.id}: {err}", exc_info=True)
    await sync_outbox_delivery(
        session,
        booking.id,
        "booking_expired_cancelled",
        errors,
        outbox_id=outbox_id,
        handled_keys=handled_keys,
        permanent_errors=permanent_errors,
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
        res_b = await session.execute(
            select(Booking)
            .options(
                selectinload(Booking.client_user),
                selectinload(Booking.master),
                selectinload(Booking.service),
            )
            .where(Booking.id == booking_id)
        )
        b = res_b.scalar_one_or_none()
        if not b:
            continue

        if action_type in ("awaiting_broadcast", "booking_awaiting_broadcast"):
            await notify_booking_awaiting_broadcast(
                session,
                bot,
                b,
                free_masters=payload.get("other_free"),
                exclude_ids=payload.get("exclude_ids"),
                outbox_id=outbox_id,
            )
        elif action_type in ("auto_assigned", "booking_auto_assigned"):
            await notify_booking_auto_assigned(
                session,
                bot,
                b,
                best_master=payload.get("best_master"),
                client_telegram_id=payload.get("client_telegram_id"),
                outbox_id=outbox_id,
            )
        elif action_type in ("unassigned_alert", "booking_expired_cancelled"):
            await notify_booking_expired_cancelled(
                session,
                bot,
                b,
                outbox_id=outbox_id,
            )
