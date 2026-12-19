"""Compatibility facade re-exporting Telegram inline keyboard builders."""

from __future__ import annotations

from ui.keyboards_admin import (
    admin_booking_keyboard,
    admin_cancel_confirmation_keyboard,
    admin_main_keyboard,
    admin_master_bind_approval_keyboard,
    admin_notification_keyboard,
    admin_reassign_keyboard,
    admin_schedule_nav_keyboard,
    admin_service_item_keyboard,
    admin_services_keyboard,
    admin_unblock_confirmation_keyboard,
    admin_unblock_list_keyboard,
)
from ui.keyboards_client import (
    client_cancel_confirmation_keyboard,
    client_main_keyboard,
    client_my_bookings_keyboard,
    client_reassign_choice_keyboard,
    master_assigned_keyboard,
    master_claim_keyboard,
    master_decline_confirmation_keyboard,
)
from ui.keyboards_common import back_to_menu_keyboard, build_pagination_row

_build_pagination_row = build_pagination_row

__all__ = [
    "_build_pagination_row",
    "admin_booking_keyboard",
    "admin_cancel_confirmation_keyboard",
    "admin_main_keyboard",
    "admin_master_bind_approval_keyboard",
    "admin_notification_keyboard",
    "admin_reassign_keyboard",
    "admin_schedule_nav_keyboard",
    "admin_service_item_keyboard",
    "admin_services_keyboard",
    "admin_unblock_confirmation_keyboard",
    "admin_unblock_list_keyboard",
    "back_to_menu_keyboard",
    "build_pagination_row",
    "client_cancel_confirmation_keyboard",
    "client_main_keyboard",
    "client_my_bookings_keyboard",
    "client_reassign_choice_keyboard",
    "master_assigned_keyboard",
    "master_claim_keyboard",
    "master_decline_confirmation_keyboard",
]
