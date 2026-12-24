from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import require_admin
from api.schemas import (
    AdminSalonGetResponse,
    AdminSalonUpdateResponse,
    SalonSettingsUpdateRequest,
)
from core.booking_service import rebase_active_deadlines_for_timezone
from core.config import settings
from core.database import get_db
from core.models import User
from core.salon_settings_service import (
    compute_salon_settings_version,
    restore_salon_settings,
    update_salon_settings,
)

router = APIRouter(prefix="/api/admin", tags=["admin"])
_salon_update_lock = asyncio.Lock()


@router.get("/salon", response_model=AdminSalonGetResponse)
async def api_admin_get_salon(
    admin_user: Annotated[User, Depends(require_admin)],
) -> dict[str, object]:
    salon_copy = dict(settings.salon)
    rules_copy = dict(settings.booking)
    return {
        "salon": salon_copy,
        "booking_rules": rules_copy,
        "version": compute_salon_settings_version(salon_copy, rules_copy),
    }


@router.put("/salon", response_model=AdminSalonUpdateResponse)
async def api_admin_update_salon(
    payload: SalonSettingsUpdateRequest,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, object]:
    update_data = {k: v for k, v in payload.model_dump().items() if v is not None}
    meaningful_keys = {k for k in update_data if k != "expected_version"}
    if not meaningful_keys:
        raise HTTPException(status_code=400, detail="Нет данных для обновления")
    async with _salon_update_lock:
        prev_salon = dict(settings.salon)
        prev_booking = dict(settings.booking)
        old_tz = str(prev_salon.get("timezone") or "Europe/Moscow")
        # Persist validated settings first so 409 conflicts or disk errors never mutate DB deadlines
        updated = await asyncio.to_thread(update_salon_settings, update_data)
        target_tz = str(updated.get("timezone") or "Europe/Moscow")
        if target_tz != old_tz or "timezone" in update_data:
            try:
                await rebase_active_deadlines_for_timezone(db, old_tz, target_tz)
            except Exception:
                await asyncio.to_thread(restore_salon_settings, prev_salon, prev_booking)
                raise
        rules_copy = dict(settings.booking)
    return {
        "success": True,
        "salon": updated,
        "booking_rules": rules_copy,
        "version": compute_salon_settings_version(updated, rules_copy),
    }
