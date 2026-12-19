from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from aiogram import Bot
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin_common import handle_admin_service_error
from api.auth import require_admin
from api.dependencies import get_bot
from api.schemas import (
    AdminBookingListItem,
    AdminManualBookingRequest,
    BookingActionMessageResponse,
    BookingStatusActionResponse,
)
from core.booking_queries import list_bookings, resolve_manual_client_telegram_id
from core.booking_service import (
    BookingOptions,
    BookingRequest,
    cancel_booking,
    complete_booking,
    confirm_booking,
    create_booking_from_request,
    get_booking_with_relations,
)
from core.database import get_db
from core.exceptions import BookingConflictError, DomainError, EntityNotFoundError
from core.logger import setup_logger
from core.models import User
from core.security import normalize_phone
from notifiers.booking_notifier import (
    notify_booking_cancelled,
    notify_booking_completed,
    notify_booking_confirmed,
    notify_manual_booking_created,
)

logger = setup_logger("api.admin.bookings")
router = APIRouter(prefix="/api/admin", tags=["admin"])


async def _run_post_commit_notification(
    db: AsyncSession,
    booking_id: int,
    label: str,
    deliver: Callable[[], Awaitable[None]],
) -> None:
    """Execute best-effort post-commit notification without failing committed HTTP responses."""
    try:
        await deliver()
    except Exception:
        logger.exception(
            "Post-commit %s notification failed for booking #%s",
            label,
            booking_id,
        )
        if db.in_transaction():
            try:
                await db.rollback()
            except Exception:
                logger.exception(
                    "Post-commit rollback failed for booking #%s",
                    booking_id,
                )


@router.get("/bookings", response_model=list[AdminBookingListItem])
async def list_admin_bookings(
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict]:
    bookings = await list_bookings(db, status_filter=status_filter, limit=limit, offset=offset)
    return [
        {
            "id": b.id,
            "date": b.booking_date.strftime("%Y-%m-%d"),
            "start_time": b.start_time.strftime("%H:%M"),
            "end_time": b.end_time.strftime("%H:%M"),
            "status": b.status,
            "client_name": b.client_name,
            "client_phone": b.client_phone,
            "client_telegram_id": b.client_user.telegram_id if b.client_user else None,
            "master_id": b.master_id,
            "master_name": b.master.full_name if b.master else "",
            "service_name": b.service.name if b.service else "",
            "service_price": float(b.price if b.price is not None else (b.service.price if b.service else 0.0)),
            "comment": b.comment,
            "created_at": b.created_at.isoformat() if b.created_at else None,
        }
        for b in bookings
    ]


@router.post("/bookings/{booking_id}/confirm", response_model=BookingStatusActionResponse)
async def api_admin_confirm(
    booking_id: int,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    bot: Annotated[Bot | None, Depends(get_bot)],
) -> dict:
    try:
        result = await confirm_booking(db, booking_id, admin_user.telegram_id, sync_cards=True)
    except (DomainError, PermissionError, LookupError, ValueError) as e:
        raise handle_admin_service_error(e) from e

    booking = result.booking
    response = {"success": True, "booking_id": booking.id, "status": booking.status}
    if result.changed and bot:
        await _run_post_commit_notification(
            db,
            booking.id,
            "confirm",
            lambda: notify_booking_confirmed(
                db,
                bot,
                booking,
                sync_cards=True,
                outbox_id=result.outbox_id,
            ),
        )
    return response


@router.post("/bookings/{booking_id}/cancel", response_model=BookingStatusActionResponse)
async def api_admin_cancel(
    booking_id: int,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    bot: Annotated[Bot | None, Depends(get_bot)],
) -> dict:
    try:
        result = await cancel_booking(
            db,
            booking_id,
            admin_user.telegram_id,
            is_admin_action=True,
            outbox_payload={
                "actor_role": "admin",
                "alert_admins": False,
                "alert_client": True,
                "sync_cards": True,
            },
        )
    except (DomainError, PermissionError, LookupError, ValueError) as e:
        raise handle_admin_service_error(e) from e

    booking = result.booking
    response = {"success": True, "booking_id": booking.id, "status": booking.status}
    if bot:
        await _run_post_commit_notification(
            db,
            booking.id,
            "cancel",
            lambda: notify_booking_cancelled(
                db,
                bot,
                booking,
                actor_role="admin",
                alert_admins=False,
                alert_client=True,
                sync_cards=True,
                outbox_id=result.outbox_id,
            ),
        )
    return response


@router.post("/bookings/{booking_id}/complete", response_model=BookingStatusActionResponse)
async def api_admin_complete(
    booking_id: int,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    bot: Annotated[Bot | None, Depends(get_bot)],
) -> dict:
    try:
        result = await complete_booking(db, booking_id, admin_user.telegram_id)
    except (DomainError, PermissionError, LookupError, ValueError) as e:
        raise handle_admin_service_error(e) from e

    booking = result.booking
    response = {"success": True, "booking_id": booking.id, "status": booking.status}
    if bot:
        await _run_post_commit_notification(
            db,
            booking.id,
            "complete",
            lambda: notify_booking_completed(
                db,
                bot,
                booking,
                sync_cards=True,
                outbox_id=result.outbox_id,
            ),
        )
    return response


@router.post("/manual-booking", response_model=BookingActionMessageResponse)
async def api_admin_manual_booking(
    payload: AdminManualBookingRequest,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    bot: Annotated[Bot | None, Depends(get_bot)],
) -> dict:
    clean_phone = payload.client_phone
    norm_phone = normalize_phone(clean_phone)
    clean_name = payload.client_name

    try:
        effective_phone = norm_phone or clean_phone
        target_tg_id = await resolve_manual_client_telegram_id(db, effective_phone)

        result = await create_booking_from_request(
            db,
            BookingRequest(
                client_telegram_id=target_tg_id,
                client_name=clean_name,
                client_phone=effective_phone,
                master_id=payload.master_id,
                service_id=payload.service_id,
                booking_date=payload.date,
                start_time=payload.start_time,
                comment=payload.comment,
                expected_price=payload.expected_price,
                expected_duration_minutes=payload.expected_duration_minutes,
            ),
            BookingOptions(
                ignore_lead_time=True,
                outbox_event_type="manual_booking_created",
                auto_confirm=True,
                actor_admin_id=admin_user.telegram_id,
            ),
        )
        booking = result.booking
        outbox_id = result.outbox_id
        booking_result_id = booking.id
        booking_result_status = booking.status
        response = {
            "success": True,
            "booking_id": booking_result_id,
            "status": booking_result_status,
            "message": "Клиент успешно записан",
        }
    except EntityNotFoundError as nf_err:
        raise HTTPException(status_code=404, detail=str(nf_err)) from nf_err
    except BookingConflictError as conflict_err:
        raise HTTPException(status_code=409, detail=str(conflict_err)) from conflict_err
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err)) from val_err
    except Exception as exc:
        logger.exception("Manual booking creation failed")
        raise HTTPException(status_code=500, detail="Внутренняя ошибка сервера при создании записи.") from exc

    if bot:
        async def _deliver_manual() -> None:
            full_booking = await get_booking_with_relations(db, booking_result_id, refresh=True)
            if full_booking:
                await notify_manual_booking_created(
                    db,
                    bot,
                    full_booking,
                    actor_admin_id=admin_user.telegram_id,
                    outbox_id=outbox_id,
                )

        await _run_post_commit_notification(
            db,
            booking_result_id,
            "manual booking",
            _deliver_manual,
        )

    return response
