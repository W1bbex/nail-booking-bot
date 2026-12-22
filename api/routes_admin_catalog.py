from __future__ import annotations

from typing import Annotated

from aiogram import Bot
from fastapi import APIRouter, Body, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import require_admin
from api.dependencies import get_bot
from api.schemas import (
    AdminMasterDeleteResponse,
    AdminMasterInviteResponse,
    AdminMasterItem,
    AdminMasterMutationResponse,
    AdminMasterToggleResponse,
    AdminServiceDeleteResponse,
    AdminServiceItem,
    AdminServiceMutationResponse,
    AdminServicePriceResponse,
    AdminServiceToggleResponse,
    MasterCreateRequest,
    MasterUpdateRequest,
    ServiceCreateRequest,
    ServiceUpdateRequest,
    ToggleActiveRequest,
    UpdatePriceRequest,
)
from core.catalog_service import (
    create_master,
    create_service,
    delete_master,
    delete_service,
    get_all_masters,
    get_all_services,
    toggle_master_active,
    toggle_service_active,
    update_master,
    update_service,
    update_service_price,
)
from core.database import get_db
from core.master_binding_service import create_master_bind_invite
from core.models import User

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/services", response_model=list[AdminServiceItem])
async def list_admin_services(
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict[str, object]]:
    services = await get_all_services(db, include_inactive=True)
    return [
        {
            "id": s.id,
            "category": s.category,
            "name": s.name,
            "description": s.description,
            "duration_minutes": s.duration_minutes,
            "price": float(s.price),
            "is_active": s.is_active,
        }
        for s in services
    ]


@router.post("/services/{service_id}/toggle", response_model=AdminServiceToggleResponse)
async def api_admin_toggle_service(
    service_id: int,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    payload: Annotated[ToggleActiveRequest | None, Body()] = None,
) -> dict[str, object]:
    service = await toggle_service_active(
        db,
        service_id,
        admin_user.telegram_id,
        target_active=payload.is_active if payload else None,
    )
    return {
        "success": True,
        "id": service.id,
        "name": service.name,
        "is_active": service.is_active,
    }


@router.post("/services", response_model=AdminServiceMutationResponse)
async def api_admin_create_service(
    payload: ServiceCreateRequest,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, object]:
    service = await create_service(
        session=db,
        category=payload.category,
        name=payload.name,
        description=payload.description,
        duration_minutes=payload.duration_minutes,
        price=payload.price,
        is_active=payload.is_active,
        admin_telegram_id=admin_user.telegram_id,
    )
    return {
        "success": True,
        "id": service.id,
        "category": service.category,
        "name": service.name,
        "description": service.description,
        "duration_minutes": service.duration_minutes,
        "price": float(service.price),
        "is_active": service.is_active,
    }


@router.put("/services/{service_id}", response_model=AdminServiceMutationResponse)
async def api_admin_update_service(
    service_id: int,
    payload: ServiceUpdateRequest,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, object]:
    service = await update_service(
        session=db,
        service_id=service_id,
        category=payload.category,
        name=payload.name,
        description=payload.description,
        duration_minutes=payload.duration_minutes,
        price=payload.price,
        is_active=payload.is_active,
        admin_telegram_id=admin_user.telegram_id,
        clear_description=("description" in payload.model_fields_set and payload.description is None),
    )
    return {
        "success": True,
        "id": service.id,
        "category": service.category,
        "name": service.name,
        "description": service.description,
        "duration_minutes": service.duration_minutes,
        "price": float(service.price),
        "is_active": service.is_active,
    }


@router.delete("/services/{service_id}", response_model=AdminServiceDeleteResponse)
async def api_admin_delete_service(
    service_id: int,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, object]:
    service = await delete_service(db, service_id, admin_user.telegram_id)
    return {
        "success": True,
        "id": service.id,
        "name": service.name,
        "message": f"Услуга «{service.name}» удалена",
    }


@router.post("/services/{service_id}/price", response_model=AdminServicePriceResponse)
async def api_admin_update_service_price(
    service_id: int,
    payload: UpdatePriceRequest,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, object]:
    service = await update_service_price(db, service_id, payload.price, admin_user.telegram_id)
    return {
        "success": True,
        "id": service.id,
        "name": service.name,
        "price": float(service.price),
    }


@router.get("/masters", response_model=list[AdminMasterItem])
async def list_admin_masters(
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict[str, object]]:
    masters = await get_all_masters(db, include_inactive=True)
    return [
        {
            "id": m.id,
            "full_name": m.full_name,
            "specialization": m.specialization,
            "experience_years": m.experience_years,
            "is_active": m.is_active,
            "telegram_username": m.telegram_username,
            "telegram_id": m.telegram_id,
        }
        for m in masters
    ]


@router.post("/masters", response_model=AdminMasterMutationResponse)
async def api_admin_create_master(
    payload: MasterCreateRequest,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, object]:
    master = await create_master(
        session=db,
        full_name=payload.full_name,
        specialization=payload.specialization,
        experience_years=payload.experience_years,
        is_active=payload.is_active,
        telegram_username=payload.telegram_username,
        telegram_id=payload.telegram_id,
        admin_telegram_id=admin_user.telegram_id,
    )
    return {
        "success": True,
        "id": master.id,
        "full_name": master.full_name,
        "specialization": master.specialization,
        "experience_years": master.experience_years,
        "is_active": master.is_active,
        "telegram_username": master.telegram_username,
        "telegram_id": master.telegram_id,
    }


@router.put("/masters/{master_id}", response_model=AdminMasterMutationResponse)
async def api_admin_update_master(
    master_id: int,
    payload: MasterUpdateRequest,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, object]:
    master = await update_master(
        session=db,
        master_id=master_id,
        full_name=payload.full_name,
        specialization=payload.specialization,
        experience_years=payload.experience_years,
        is_active=payload.is_active,
        telegram_username=payload.telegram_username,
        telegram_id=payload.telegram_id,
        admin_telegram_id=admin_user.telegram_id,
        clear_telegram_id=("telegram_id" in payload.model_fields_set and payload.telegram_id is None),
    )
    return {
        "success": True,
        "id": master.id,
        "full_name": master.full_name,
        "specialization": master.specialization,
        "experience_years": master.experience_years,
        "is_active": master.is_active,
        "telegram_username": master.telegram_username,
        "telegram_id": master.telegram_id,
    }


@router.post("/masters/{master_id}/invite", response_model=AdminMasterInviteResponse)
async def api_admin_create_master_invite(
    master_id: int,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    bot: Annotated[Bot | None, Depends(get_bot)],
) -> dict[str, object]:
    bot_username: str | None = None
    if bot is not None:
        try:
            me = await bot.get_me()
            bot_username = getattr(me, "username", None)
        except Exception:
            bot_username = None
    invite = await create_master_bind_invite(
        db,
        master_id,
        admin_user.telegram_id,
        bot_username=bot_username,
    )
    return {
        "success": True,
        "master_id": invite.master_id,
        "master_name": invite.master_name,
        "token": invite.token,
        "deep_link": invite.deep_link,
        "expires_at": invite.expires_at.isoformat() + "Z",
    }


@router.post("/masters/{master_id}/toggle", response_model=AdminMasterToggleResponse)
async def api_admin_toggle_master(
    master_id: int,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    payload: Annotated[ToggleActiveRequest | None, Body()] = None,
) -> dict[str, object]:
    master = await toggle_master_active(
        db,
        master_id,
        admin_user.telegram_id,
        target_active=payload.is_active if payload else None,
    )
    return {
        "success": True,
        "id": master.id,
        "full_name": master.full_name,
        "is_active": master.is_active,
    }


@router.delete("/masters/{master_id}", response_model=AdminMasterDeleteResponse)
async def api_admin_delete_master(
    master_id: int,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, object]:
    master = await delete_master(db, master_id, admin_user.telegram_id)
    return {
        "success": True,
        "id": master.id,
        "full_name": master.full_name,
        "message": f"Мастер «{master.full_name}» удалён",
    }
