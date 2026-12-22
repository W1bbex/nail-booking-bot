"""Compatibility facade re-exporting admin schedule-block and service-catalog handlers."""

from __future__ import annotations

from core.database import get_session
from handlers.admin_blocks import (
    admin_blocks_router,
    cb_admin_unblock_item,
    cb_admin_unblock_prompt,
    cb_block_apply,
    cb_block_choose_date,
    cb_block_choose_master,
    cb_block_prompt,
    handle_cmd_block,
    handle_unblock_id_cmd,
    handle_unblock_list,
)
from handlers.admin_services import (
    CatalogAdminStates,
    admin_services_router,
    cb_service_card,
    cb_service_price_prompt,
    cb_service_toggle,
    handle_input_service_price,
    handle_services_admin,
)
from handlers.telegram_utils import check_admin

__all__ = [
    "CatalogAdminStates",
    "admin_blocks_router",
    "admin_services_router",
    "cb_admin_unblock_item",
    "cb_admin_unblock_prompt",
    "cb_block_apply",
    "cb_block_choose_date",
    "cb_block_choose_master",
    "cb_block_prompt",
    "cb_service_card",
    "cb_service_price_prompt",
    "cb_service_toggle",
    "check_admin",
    "get_session",
    "handle_cmd_block",
    "handle_input_service_price",
    "handle_services_admin",
    "handle_unblock_id_cmd",
    "handle_unblock_list",
]
