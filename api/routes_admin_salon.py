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
from core.logger import setup_logger
from core.models import User
from core.salon_settings_service import (
    SalonSettingsConflictError,
    compute_salon_settings_version,
    update_salon_settings,
    validate_salon_settings_update,
)

logger = setup_logger("api.admin.salon")
router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/salon", response_model=AdminSalonGetResponse)
async def api_admin_get_salon(
    admin_user: Annotated[User, Depends(require_admin)],
) -> dict:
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
) -> dict:
    update_data = {k: v for k, v in payload.model_dump().items() if v is not None}
    meaningful_keys = {k for k in update_data if k != "expected_version"}
    if not meaningful_keys:
        raise HTTPException(status_code=400, detail="Нет данных для обновления")
    old_tz = str(settings.salon.get("timezone") or "Europe/Moscow")
    try:
        preview = await asyncio.to_thread(validate_salon_settings_update, update_data)
        target_tz = str(preview.get("timezone") or "Europe/Moscow")
        if target_tz != old_tz or "timezone" in update_data:
            await rebase_active_deadlines_for_timezone(db, old_tz, target_tz)
        updated = await asyncio.to_thread(update_salon_settings, update_data)
        rules_copy = dict(settings.booking)
        return {
            "success": True,
            "salon": updated,
            "booking_rules": rules_copy,
            "version": compute_salon_settings_version(updated, rules_copy),
        }
    except SalonSettingsConflictError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("Failed to update salon settings")
        raise HTTPException(status_code=500, detail="Внутренняя ошибка сервера при сохранении настроек.") from e
