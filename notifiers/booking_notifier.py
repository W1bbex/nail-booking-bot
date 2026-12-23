"""Compatibility facade re-exporting booking notification helpers."""

from __future__ import annotations

from notifiers.assignment_notifiers import (
    dispatch_expired_booking_notifications,
    notify_booking_auto_assigned,
    notify_booking_awaiting_broadcast,
    notify_booking_expired_cancelled,
    notify_client_accepted_any_master,
    notify_master_claimed,
    notify_master_declined,
)
from notifiers.card_sync import sync_booking_messages
from notifiers.delivery_engine import (
    DeliveryContext,
    init_delivery_tracking,
    parse_declined_ids,
    run_outbox_notification,
)
from notifiers.lifecycle_notifiers import (
    notify_booking_cancelled,
    notify_booking_completed,
    notify_booking_confirmed,
    notify_booking_created,
    notify_booking_reassigned,
    notify_manual_booking_created,
)
from ui.dashboards import notification_booking_confirmed

__all__ = [
    "DeliveryContext",
    "dispatch_expired_booking_notifications",
    "init_delivery_tracking",
    "notification_booking_confirmed",
    "notify_booking_auto_assigned",
    "notify_booking_awaiting_broadcast",
    "notify_booking_cancelled",
    "notify_booking_completed",
    "notify_booking_confirmed",
    "notify_booking_created",
    "notify_booking_expired_cancelled",
    "notify_booking_reassigned",
    "notify_client_accepted_any_master",
    "notify_manual_booking_created",
    "notify_master_claimed",
    "notify_master_declined",
    "parse_declined_ids",
    "run_outbox_notification",
    "sync_booking_messages",
]
