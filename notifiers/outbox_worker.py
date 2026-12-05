import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.models import Booking
from notifiers.booking_notifier import (
    notify_booking_auto_assigned,
    notify_booking_awaiting_broadcast,
    notify_booking_cancelled,
    notify_booking_completed,
    notify_booking_confirmed,
    notify_booking_created,
    notify_booking_expired_cancelled,
    notify_booking_reassigned,
    notify_client_accepted_any_master,
    notify_manual_booking_created,
    notify_master_claimed,
    notify_master_declined,
)
from notifiers.outbox_store import claim_outbox_entry, fetch_due_outbox_entries


async def process_notification_outbox(
    session: AsyncSession,
    bot: Any,
    *,
    limit: int = 20,
) -> int:
    """Claim and dispatch due pending/expired-lease NotificationOutbox entries."""
    if not bot:
        return 0
    rows = await fetch_due_outbox_entries(session, limit=limit)
    processed = 0
    for entry in rows:
        if not await claim_outbox_entry(session, entry.id):
            continue

        booking = (
            await session.execute(
                select(Booking)
                .options(
                    selectinload(Booking.client_user),
                    selectinload(Booking.master),
                    selectinload(Booking.service),
                )
                .where(Booking.id == entry.booking_id)
            )
        ).scalar_one_or_none()
        if booking is None:
            entry.status = "failed"
            entry.next_attempt_at = None
            entry.last_error = "Booking record not found"
            await session.commit()
            continue

        try:
            payload = json.loads(entry.payload_json or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except ValueError:
            payload = {}

        skip_chats = {int(x) for x in payload.get("handled_chats", []) if isinstance(x, int)}

        if entry.event_type == "booking_created":
            await notify_booking_created(
                session,
                bot,
                booking,
                client_telegram_id=payload.get("client_telegram_id"),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "manual_booking_created":
            await notify_manual_booking_created(
                session,
                bot,
                booking,
                actor_admin_id=payload.get("actor_admin_id"),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_confirmed":
            await notify_booking_confirmed(
                session,
                bot,
                booking,
                sync_cards=bool(payload.get("sync_cards", False)),
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_cancelled":
            await notify_booking_cancelled(
                session,
                bot,
                booking,
                actor_role=payload.get("actor_role", "client"),
                alert_admins=bool(payload.get("alert_admins", True)),
                alert_client=bool(payload.get("alert_client", True)),
                sync_cards=bool(payload.get("sync_cards", False)),
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_reassigned":
            await notify_booking_reassigned(
                session,
                bot,
                booking,
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_completed":
            await notify_booking_completed(
                session,
                bot,
                booking,
                sync_cards=bool(payload.get("sync_cards", True)),
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_claimed":
            await notify_master_claimed(
                session,
                bot,
                booking,
                claimer_telegram_id=int(payload.get("claimer_telegram_id") or 0),
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_declined":
            await notify_master_declined(
                session,
                bot,
                booking,
                flow_status=str(payload.get("flow_status") or ""),
                master_name=str(payload.get("master_name") or "Мастер"),
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "client_accepted_any_master":
            await notify_client_accepted_any_master(
                session,
                bot,
                booking,
                exclude_ids=payload.get("exclude_ids"),
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_awaiting_broadcast":
            await notify_booking_awaiting_broadcast(
                session,
                bot,
                booking,
                exclude_ids=payload.get("exclude_ids"),
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_auto_assigned":
            await notify_booking_auto_assigned(
                session,
                bot,
                booking,
                client_telegram_id=payload.get("client_telegram_id"),
                master_name=payload.get("master_name"),
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        elif entry.event_type == "booking_expired_cancelled":
            await notify_booking_expired_cancelled(
                session,
                bot,
                booking,
                sync_cards=bool(payload.get("sync_cards", True)),
                dedup_sent=True,
                outbox_id=entry.id,
                skip_chats=skip_chats,
                _already_claimed=True,
            )
        else:
            entry.status = "failed"
            entry.next_attempt_at = None
            entry.last_error = f"Unknown event_type: {entry.event_type}"
            await session.commit()
        processed += 1
    return processed
