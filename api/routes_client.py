import hashlib
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from aiogram import Bot
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.dependencies import get_bot
from api.schemas import BookingPayloadBase
from core.booking_service import (
    cancel_booking,
    create_booking,
)
from core.config import settings
from core.database import get_db
from core.exceptions import BookingConflictError, EntityNotFoundError
from core.logger import setup_logger
from core.models import Booking, Master, Service, User
from core.security import get_current_user
from core.slot_service import get_available_slots
from notifiers.booking_notifier import (
    notify_booking_cancelled,
    notify_booking_created,
)

logger = setup_logger("api.client")
router = APIRouter(prefix="/api", tags=["client"])

# Reference to global bot instance set on startup for live notifications
telegram_bot_instance = None


class BookingCreateRequest(BookingPayloadBase):
    pass


@router.get("/salon")
async def get_salon_info() -> Dict[str, Any]:
    return {
        "salon": settings.salon,
        "booking_rules": settings.booking,
        "server": {
            "dev_mode": settings.dev_mode,
            "public_url": settings.public_url,
        },
    }


@router.get("/me")
async def get_me(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    master_query = select(Master).where(
        Master.telegram_id == current_user.telegram_id,
        Master.archived_at.is_(None),
    ).order_by(Master.id.desc())
    master = (await db.execute(master_query)).scalars().first()
    return {
        "telegram_id": current_user.telegram_id,
        "full_name": current_user.full_name,
        "phone": current_user.phone,
        "role": current_user.role,
        "is_admin": settings.is_admin(current_user.telegram_id),
        "is_master": master is not None,
        "master_id": master.id if master else None,
    }


@router.get("/services")
async def list_services(db: AsyncSession = Depends(get_db)) -> List[Dict[str, Any]]:
    res = await db.execute(
        select(Service)
        .where(Service.is_active.is_(True), Service.archived_at.is_(None))
        .order_by(Service.category, Service.price)
    )
    services = res.scalars().all()
    return [
        {
            "id": s.id,
            "category": s.category,
            "name": s.name,
            "description": s.description,
            "duration_minutes": s.duration_minutes,
            "price": float(s.price),
        }
        for s in services
    ]


@router.get("/masters")
async def list_masters(db: AsyncSession = Depends(get_db)) -> List[Dict[str, Any]]:
    res = await db.execute(
        select(Master)
        .where(Master.is_active.is_(True), Master.archived_at.is_(None))
        .order_by(Master.id)
    )
    masters = res.scalars().all()
    return [
        {
            "id": m.id,
            "full_name": m.full_name,
            "specialization": m.specialization,
            "experience_years": m.experience_years,
        }
        for m in masters
    ]


@router.get("/slots")
async def list_available_slots(
    master_id: int = Query(...),
    service_id: int = Query(...),
    date_str: str = Query(..., alias="date"),
    include_unavailable: bool = Query(False),
    db: AsyncSession = Depends(get_db),
) -> List[Dict[str, Any]]:
    try:
        target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Неверный формат даты, ожидается ГГГГ-ММ-ДД")

    slots = await get_available_slots(
        session=db,
        master_id=master_id,
        service_id=service_id,
        target_date=target_date,
        include_unavailable=include_unavailable,
    )
    return slots


@router.post("/bookings")
async def api_create_booking(
    payload: BookingCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    bot: Optional[Bot] = Depends(get_bot),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key", max_length=128),
) -> Dict[str, Any]:
    clean_idem_key = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
    idem_hash = None
    if clean_idem_key:
        idem_payload = {
            "master_id": payload.master_id,
            "service_id": payload.service_id,
            "date": payload.date.isoformat(),
            "start_time": payload.start_time.strftime("%H:%M"),
            "client_name": payload.client_name,
            "client_phone": payload.client_phone,
            "comment": payload.comment,
        }
        idem_hash = hashlib.sha256(
            json.dumps(idem_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

    try:
        booking = await create_booking(
            session=db,
            client_telegram_id=current_user.telegram_id,
            client_name=payload.client_name,
            client_phone=payload.client_phone,
            master_id=payload.master_id,
            service_id=payload.service_id,
            booking_date=payload.date,
            start_time=payload.start_time,
            comment=payload.comment,
            idempotency_key=clean_idem_key,
            idempotency_hash=idem_hash,
        )

        # Reload booking with relations for notifications and safe response serialization
        res = await db.execute(
            select(Booking)
            .options(
                selectinload(Booking.client_user),
                selectinload(Booking.master),
                selectinload(Booking.service),
            )
            .where(Booking.id == booking.id)
        )
        full_booking = res.scalar_one_or_none() or booking

        # Notify salon admins, masters, and client via Telegram Bot if running
        if bot and full_booking and not getattr(booking, "_idempotent_replay", False):
            await notify_booking_created(
                db,
                bot,
                full_booking,
                client_telegram_id=current_user.telegram_id,
                outbox_id=getattr(booking, "_outbox_id", None),
            )

        master_info = None
        if full_booking and full_booking.master:
            master_info = {
                "id": full_booking.master.id,
                "full_name": full_booking.master.full_name,
            }

        return {
            "success": True,
            "booking_id": booking.id,
            "status": booking.status,
            "master": master_info,
            "message": "Заявка на запись успешно оформлена",
        }
    except EntityNotFoundError as nf_err:
        raise HTTPException(status_code=404, detail=str(nf_err))
    except BookingConflictError as conflict_err:
        raise HTTPException(status_code=409, detail=str(conflict_err))
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err))
    except Exception:
        logger.exception("Failed to create booking")
        raise HTTPException(status_code=500, detail="Внутренняя ошибка сервера. Пожалуйста, попробуйте позже.")


@router.get("/bookings")
async def list_my_bookings(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[Dict[str, Any]]:
    res = await db.execute(
        select(Booking)
        .options(selectinload(Booking.service), selectinload(Booking.master))
        .where(Booking.client_user_id == current_user.id)
        .order_by(desc(Booking.booking_date), desc(Booking.start_time))
    )
    bookings = res.scalars().all()
    return [
        {
            "id": b.id,
            "date": b.booking_date.strftime("%Y-%m-%d"),
            "start_time": b.start_time.strftime("%H:%M"),
            "end_time": b.end_time.strftime("%H:%M"),
            "status": b.status,
            "service_name": b.service.name if b.service else "",
            "service_duration": b.service.duration_minutes if b.service else 60,
            "service_price": float(b.price if b.price is not None else (b.service.price if b.service else 0.0)),
            "master_name": b.master.full_name if b.master else "",
            "comment": b.comment,
        }
        for b in bookings
    ]


@router.post("/bookings/{booking_id}/cancel")
async def api_cancel_booking(
    booking_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    bot: Optional[Bot] = Depends(get_bot),
) -> Dict[str, Any]:
    try:
        actor_role = "admin" if settings.is_admin(current_user.telegram_id) else "client"
        booking = await cancel_booking(
            session=db,
            booking_id=booking_id,
            actor_telegram_id=current_user.telegram_id,
            is_admin_action=settings.is_admin(current_user.telegram_id),
            outbox_payload={"actor_role": actor_role, "alert_admins": True, "alert_client": True, "sync_cards": True},
        )
        if bot:
            await notify_booking_cancelled(
                db,
                bot,
                booking,
                actor_role=actor_role,
                alert_admins=True,
                outbox_id=getattr(booking, "_outbox_id", None),
            )

        return {
            "success": True,
            "booking_id": booking.id,
            "status": booking.status,
            "message": "Запись успешно отменена",
        }
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except EntityNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
