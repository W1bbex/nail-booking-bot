import asyncio

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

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
)
from core.security import require_admin

logger = setup_logger("api.admin.salon")
router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/salon", response_model=AdminSalonGetResponse)
async def api_admin_get_salon(
    admin_user: User = Depends(require_admin),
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
    admin_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    update_data = {k: v for k, v in payload.model_dump().items() if v is not None}
    meaningful_keys = {k for k in update_data if k != "expected_version"}
    if not meaningful_keys:
        raise HTTPException(status_code=400, detail="Нет данных для обновления")
    old_tz = str(settings.salon.get("timezone") or "Europe/Moscow")
    try:
        updated = await asyncio.to_thread(update_salon_settings, update_data)
        new_tz = str(updated.get("timezone") or "Europe/Moscow")
        if new_tz != old_tz:
            await rebase_active_deadlines_for_timezone(db, old_tz, new_tz)
        rules_copy = dict(settings.booking)
        return {
            "success": True,
            "salon": updated,
            "booking_rules": rules_copy,
            "version": compute_salon_settings_version(updated, rules_copy),
        }
    except SalonSettingsConflictError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Failed to update salon settings")
        raise HTTPException(status_code=500, detail="Внутренняя ошибка сервера при сохранении настроек.")
