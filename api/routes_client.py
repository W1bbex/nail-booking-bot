from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Annotated

from aiogram import Bot
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import get_current_user
from api.dependencies import get_bot
from api.schemas import (
    BookingActionMessageResponse,
    BookingCreateRequest,
    BookingCreateResponse,
    ClientBookingItem,
    ClientMasterItem,
    ClientServiceItem,
    CurrentUserResponse,
    SalonInfoResponse,
    SlotItemResponse,
)
from core.booking_assignment_service import client_reassign_booking_from_request
from core.booking_deadlines import is_deadline_expired, parse_declined_master_ids
from core.booking_queries import list_client_bookings
from core.booking_service import (
    BookingOptions,
    BookingRequest,
    cancel_booking,
    create_booking_from_request,
    get_booking_with_relations,
    get_client_cancel_block_reason,
)
from core.catalog_service import (
    get_all_masters,
    get_all_services,
    get_master_by_telegram_id,
)
from core.config import get_salon_now, settings
from core.database import get_db
from core.exceptions import BookingConflictError, DomainPermissionError, EntityNotFoundError
from core.logger import setup_logger
from core.models import ACTIVE_BOOKING_STATUSES, Booking, User, get_booking_duration_minutes
from core.slot_service import get_available_slots
from notifiers.booking_notifier import (
    notify_booking_cancelled,
    notify_booking_created,
)

logger = setup_logger("api.client")
router = APIRouter(prefix="/api", tags=["client"])


@router.get("/salon", response_model=SalonInfoResponse)
async def get_salon_info() -> dict:
    return {
        "salon": dict(settings.salon),
        "booking_rules": dict(settings.booking),
        "server": {
            "dev_mode": settings.dev_mode,
            "public_url": settings.public_url,
        },
    }


@router.get("/me", response_model=CurrentUserResponse)
async def get_me(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    master = await get_master_by_telegram_id(db, current_user.telegram_id)
    return {
        "telegram_id": current_user.telegram_id,
        "full_name": current_user.full_name,
        "phone": current_user.phone,
        "role": current_user.role,
        "is_admin": settings.is_admin(current_user.telegram_id),
        "is_master": master is not None,
        "master_id": master.id if master else None,
    }


@router.get("/services", response_model=list[ClientServiceItem])
async def list_services(db: Annotated[AsyncSession, Depends(get_db)]) -> list[dict]:
    services = await get_all_services(db, include_inactive=False, order_by_price=True)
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


@router.get("/masters", response_model=list[ClientMasterItem])
async def list_masters(db: Annotated[AsyncSession, Depends(get_db)]) -> list[dict]:
    masters = await get_all_masters(db, include_inactive=False)
    return [
        {
            "id": m.id,
            "full_name": m.full_name,
            "specialization": m.specialization,
            "experience_years": m.experience_years,
        }
        for m in masters
    ]


@router.get("/slots", response_model=list[SlotItemResponse])
async def list_available_slots(
    request: Request,
    master_id: Annotated[int, Query()],
    service_id: Annotated[int, Query()],
    date_str: Annotated[str, Query(alias="date")],
    db: Annotated[AsyncSession, Depends(get_db)],
    include_unavailable: Annotated[bool, Query()] = False,
    reassign_booking_id: Annotated[int | None, Query(gt=0)] = None,
    x_telegram_init_data: Annotated[str | None, Header(alias="X-Telegram-Init-Data")] = None,
    x_dev_user_id: Annotated[str | None, Header(alias="X-Dev-User-Id")] = None,
) -> list[dict]:
    try:
        target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Неверный формат даты, ожидается ГГГГ-ММ-ДД") from e

    exclude_booking_id: int | None = None
    exclude_master_ids_for_slot = None
    if reassign_booking_id is not None:
        current_user = await get_current_user(
            request=request,
            x_telegram_init_data=x_telegram_init_data,
            x_dev_user_id=x_dev_user_id,
            db=db,
        )
        booking = await get_booking_with_relations(db, reassign_booking_id)
        if not booking:
            raise HTTPException(status_code=404, detail="Запись не найдена")
        if not booking.client_user or booking.client_user.telegram_id != current_user.telegram_id:
            raise HTTPException(status_code=403, detail="Вы можете просматривать слоты только для своей записи")
        if booking.status != "awaiting_client_choice":
            raise HTTPException(status_code=400, detail="Запись больше не ожидает выбора другого мастера")
        if is_deadline_expired(
            booking.client_reassign_deadline, booking.deadline_tz, now_salon=get_salon_now()
        ):
            raise HTTPException(status_code=400, detail="Время на выбор другого мастера истекло")
        exclude_booking_id = booking.id
        declined_ids = parse_declined_master_ids(booking.declined_master_ids)
        if declined_ids:
            exclude_master_ids_for_slot = (booking.booking_date, booking.start_time, declined_ids)

    return await get_available_slots(
        session=db,
        master_id=master_id,
        service_id=service_id,
        target_date=target_date,
        include_unavailable=include_unavailable,
        exclude_booking_id=exclude_booking_id,
        exclude_master_ids_for_slot=exclude_master_ids_for_slot,
    )


async def _rollback_post_commit_work(db: AsyncSession, booking_id: int) -> None:
    if db.in_transaction():
        try:
            await db.rollback()
        except Exception:
            logger.exception("Post-commit rollback failed for booking #%s", booking_id)


async def _load_post_commit_booking(db: AsyncSession, booking_id: int) -> Booking | None:
    try:
        return await get_booking_with_relations(db, booking_id)
    except Exception:
        logger.exception("Post-commit booking reload failed for booking #%s", booking_id)
        await _rollback_post_commit_work(db, booking_id)
        return None


def _booking_master_info(booking: Booking | None, booking_id: int) -> dict[str, object] | None:
    if booking is None:
        return None
    try:
        master = booking.master
        if master is None:
            return None
        return {"id": master.id, "full_name": master.full_name}
    except Exception:
        logger.exception("Post-commit master projection failed for booking #%s", booking_id)
        return None


async def _deliver_booking_created_best_effort(
    db: AsyncSession,
    bot: Bot,
    booking: Booking,
    *,
    booking_id: int,
    client_telegram_id: int,
    outbox_id: int | None,
    sync_cards: bool = False,
    exclude_ids: list[int] | None = None,
    dedup_sent: bool = False,
) -> None:
    try:
        await notify_booking_created(
            db,
            bot,
            booking,
            client_telegram_id=client_telegram_id,
            sync_cards=sync_cards,
            exclude_ids=exclude_ids,
            dedup_sent=dedup_sent,
            outbox_id=outbox_id,
        )
    except Exception:
        logger.exception("Post-commit notification failed for booking #%s", booking_id)
        await _rollback_post_commit_work(db, booking_id)


@router.post("/bookings", response_model=BookingCreateResponse)
async def api_create_booking(
    payload: BookingCreateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    bot: Annotated[Bot | None, Depends(get_bot)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=128)] = None,
) -> dict:
    clean_idem_key = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
    idem_hash = None
    if clean_idem_key:
        idem_payload: dict[str, object] = {
            "master_id": payload.master_id,
            "service_id": payload.service_id,
            "date": payload.date.isoformat(),
            "start_time": payload.start_time.strftime("%H:%M"),
            "client_name": payload.client_name,
            "client_phone": payload.client_phone,
            "comment": payload.comment,
        }
        if payload.expected_price is not None:
            idem_payload["expected_price"] = payload.expected_price
        if payload.expected_duration_minutes is not None:
            idem_payload["expected_duration_minutes"] = payload.expected_duration_minutes
        idem_hash = hashlib.sha256(
            json.dumps(idem_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

    try:
        result = await create_booking_from_request(
            db,
            BookingRequest(
                client_telegram_id=current_user.telegram_id,
                client_name=payload.client_name,
                client_phone=payload.client_phone,
                master_id=payload.master_id,
                service_id=payload.service_id,
                booking_date=payload.date,
                start_time=payload.start_time,
                comment=payload.comment,
                expected_price=payload.expected_price,
                expected_duration_minutes=payload.expected_duration_minutes,
            ),
            BookingOptions(idempotency_key=clean_idem_key, idempotency_hash=idem_hash),
        )
        booking = result.booking
        booking_id_val = booking.id
        booking_status = booking.status

        full_booking = await _load_post_commit_booking(db, booking_id_val)
        response = {
            "success": True,
            "booking_id": booking_id_val,
            "status": booking_status,
            "master": _booking_master_info(full_booking, booking_id_val),
            "message": "Заявка на запись успешно оформлена",
        }
        if bot and full_booking and not result.idempotent_replay:
            await _deliver_booking_created_best_effort(
                db,
                bot,
                full_booking,
                booking_id=booking_id_val,
                client_telegram_id=current_user.telegram_id,
                outbox_id=result.outbox_id,
            )
        return response
    except EntityNotFoundError as nf_err:
        raise HTTPException(status_code=404, detail=str(nf_err)) from nf_err
    except BookingConflictError as conflict_err:
        raise HTTPException(status_code=409, detail=str(conflict_err)) from conflict_err
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err)) from val_err
    except Exception as exc:
        logger.exception("Failed to create booking")
        raise HTTPException(status_code=500, detail="Внутренняя ошибка сервера. Пожалуйста, попробуйте позже.") from exc


@router.post("/bookings/{booking_id}/reassign", response_model=BookingCreateResponse)
async def api_reassign_booking(
    booking_id: int,
    payload: BookingCreateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    bot: Annotated[Bot | None, Depends(get_bot)],
) -> dict:
    try:
        result = await client_reassign_booking_from_request(
            db,
            booking_id,
            BookingRequest(
                client_telegram_id=current_user.telegram_id,
                client_name=payload.client_name,
                client_phone=payload.client_phone,
                master_id=payload.master_id,
                service_id=payload.service_id,
                booking_date=payload.date,
                start_time=payload.start_time,
                comment=payload.comment,
                expected_price=payload.expected_price,
                expected_duration_minutes=payload.expected_duration_minutes,
            ),
        )
        booking = result.booking
        booking_id_val = booking.id
        booking_status = booking.status
        declined_ids = parse_declined_master_ids(booking.declined_master_ids)

        full_booking = await _load_post_commit_booking(db, booking_id_val)
        response = {
            "success": True,
            "booking_id": booking_id_val,
            "status": booking_status,
            "master": _booking_master_info(full_booking, booking_id_val),
            "message": "Заявка успешно обновлена и отправлена новому мастеру",
        }
        if bot and full_booking:
            await _deliver_booking_created_best_effort(
                db,
                bot,
                full_booking,
                booking_id=booking_id_val,
                client_telegram_id=current_user.telegram_id,
                outbox_id=result.outbox_id,
                sync_cards=True,
                exclude_ids=declined_ids or None,
                dedup_sent=True,
            )
        return response
    except DomainPermissionError as perm_err:
        raise HTTPException(status_code=403, detail=str(perm_err)) from perm_err
    except EntityNotFoundError as nf_err:
        raise HTTPException(status_code=404, detail=str(nf_err)) from nf_err
    except BookingConflictError as conflict_err:
        raise HTTPException(status_code=409, detail=str(conflict_err)) from conflict_err
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err)) from val_err
    except Exception as exc:
        logger.exception(f"Failed to reassign booking #{booking_id}")
        raise HTTPException(status_code=500, detail="Внутренняя ошибка сервера. Пожалуйста, попробуйте позже.") from exc


@router.get("/bookings", response_model=list[ClientBookingItem])
async def list_my_bookings(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict]:
    bookings = await list_client_bookings(db, current_user.id)
    now_salon = get_salon_now()
    items = []
    for b in bookings:
        cancel_reason = get_client_cancel_block_reason(b, now_salon=now_salon)
        items.append(
            {
                "id": b.id,
                "date": b.booking_date.strftime("%Y-%m-%d"),
                "start_time": b.start_time.strftime("%H:%M"),
                "end_time": b.end_time.strftime("%H:%M"),
                "status": b.status,
                "service_id": b.service_id,
                "service_name": b.service.name if b.service else "",
                "service_duration": get_booking_duration_minutes(b),
                "service_price": float(b.price if b.price is not None else (b.service.price if b.service else 0.0)),
                "master_id": b.master_id,
                "master_name": b.master.full_name if b.master else "",
                "comment": b.comment,
                "can_cancel": cancel_reason is None,
                "cancel_disabled_reason": cancel_reason if b.status in ACTIVE_BOOKING_STATUSES else None,
            }
        )
    return items


@router.post("/bookings/{booking_id}/cancel", response_model=BookingActionMessageResponse)
async def api_cancel_booking(
    booking_id: int,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    bot: Annotated[Bot | None, Depends(get_bot)],
) -> dict:
    try:
        actor_role = "admin" if settings.is_admin(current_user.telegram_id) else "client"
        result = await cancel_booking(
            session=db,
            booking_id=booking_id,
            actor_telegram_id=current_user.telegram_id,
            is_admin_action=settings.is_admin(current_user.telegram_id),
            outbox_payload={"actor_role": actor_role, "alert_admins": True, "alert_client": True, "sync_cards": True},
        )
        booking = result.booking
        booking_id_val = booking.id
        booking_status = booking.status
        response = {
            "success": True,
            "booking_id": booking_id_val,
            "status": booking_status,
            "message": "Запись успешно отменена",
        }
        if bot:
            try:
                await notify_booking_cancelled(
                    db,
                    bot,
                    booking,
                    actor_role=actor_role,
                    alert_admins=True,
                    outbox_id=result.outbox_id,
                )
            except Exception as notify_err:
                logger.warning(
                    f"Post-commit cancellation notification error for booking #{booking_id_val}: {notify_err}"
                )
                await _rollback_post_commit_work(db, booking_id_val)
        return response
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except EntityNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
