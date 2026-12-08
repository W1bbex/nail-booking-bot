import asyncio

from fastapi import APIRouter, Depends, HTTPException

from api.schemas import (
    AdminSalonGetResponse,
    AdminSalonUpdateResponse,
    SalonSettingsUpdateRequest,
)
from core.config import settings
from core.logger import setup_logger
from core.models import User
from core.salon_settings_service import update_salon_settings
from core.security import require_admin

logger = setup_logger("api.admin.salon")
router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/salon", response_model=AdminSalonGetResponse)
async def api_admin_get_salon(
    admin_user: User = Depends(require_admin),
) -> dict:
    return {"salon": dict(settings.salon), "booking_rules": dict(settings.booking)}


@router.put("/salon", response_model=AdminSalonUpdateResponse)
async def api_admin_update_salon(
    payload: SalonSettingsUpdateRequest,
    admin_user: User = Depends(require_admin),
) -> dict:
    update_data = {k: v for k, v in payload.model_dump().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="Нет данных для обновления")
    try:
        updated = await asyncio.to_thread(update_salon_settings, update_data)
        return {"success": True, "salon": updated, "booking_rules": dict(settings.booking)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Failed to update salon settings")
        raise HTTPException(status_code=500, detail="Внутренняя ошибка сервера при сохранении настроек.")
