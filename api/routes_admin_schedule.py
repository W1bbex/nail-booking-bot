from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin_common import handle_admin_service_error
from api.auth import require_admin
from api.schemas import (
    AdminBlockResponse,
    AdminScheduleResponse,
    AdminUnblockResponse,
    BlockIntervalRequest,
)
from core.analytics_service import calculate_schedule_stats
from core.config import get_salon_now
from core.database import get_db
from core.exceptions import DomainError
from core.models import User
from core.schedule_service import (
    block_all_masters_time_interval,
    block_time_interval,
    build_block_fingerprint,
    get_day_schedule,
    unblock_time_interval,
)
from core.validation import parse_strict_date, parse_strict_time

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/schedule", response_model=AdminScheduleResponse)
async def get_admin_schedule(
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    date_str: Annotated[str | None, Query(alias="date")] = None,
) -> dict:
    if date_str:
        try:
            target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError as e:
            raise HTTPException(status_code=400, detail="Неверный формат даты") from e
    else:
        target_date = get_salon_now().date()

    bookings, blocks = await get_day_schedule(db, target_date)
    stats = calculate_schedule_stats(bookings)

    return {
        "date": target_date.strftime("%Y-%m-%d"),
        "stats": stats,
        "bookings": [
            {
                "id": b.id,
                "start_time": b.start_time.strftime("%H:%M"),
                "end_time": b.end_time.strftime("%H:%M"),
                "status": b.status,
                "client_name": b.client_name,
                "client_phone": b.client_phone,
                "client_telegram_id": b.client_user.telegram_id if b.client_user else None,
                "service_name": b.service.name if b.service else "",
                "service_price": float(b.price if b.price is not None else (b.service.price if b.service else 0.0)),
                "master_id": b.master_id,
                "master_name": b.master.full_name if b.master else "",
                "comment": b.comment,
            }
            for b in bookings
        ],
        "blocked_intervals": [
            {
                "id": blk.id,
                "master_id": blk.master_id,
                "master_name": blk.master.full_name if blk.master else "",
                "start_time": blk.start_time.strftime("%H:%M"),
                "end_time": blk.end_time.strftime("%H:%M"),
                "reason": blk.reason,
                "token": build_block_fingerprint(blk),
            }
            for blk in blocks
        ],
    }


@router.delete("/block/{interval_id}", response_model=AdminUnblockResponse)
async def api_admin_unblock(
    interval_id: int,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    expected_date: Annotated[str | None, Query()] = None,
    expected_token: Annotated[str | None, Query()] = None,
) -> dict:
    parsed_expected_date = None
    if expected_date is not None and expected_date.strip():
        try:
            parsed_expected_date = parse_strict_date(expected_date.strip())
        except (ValueError, TypeError) as parse_err:
            raise HTTPException(
                status_code=400,
                detail=f"Некорректный формат expected_date: {parse_err}",
            ) from parse_err
    cleaned_token = expected_token.strip() if expected_token is not None and expected_token.strip() else None
    try:
        interval = await unblock_time_interval(
            db,
            interval_id,
            admin_user.telegram_id,
            expected_date=parsed_expected_date,
            expected_token=cleaned_token,
        )
        return {"success": True, "id": interval.id, "message": "Интервал успешно разблокирован"}
    except (DomainError, PermissionError, LookupError, ValueError) as e:
        raise handle_admin_service_error(e) from e


@router.post("/block", response_model=AdminBlockResponse)
async def api_admin_block(
    payload: BlockIntervalRequest,
    admin_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    try:
        b_date = parse_strict_date(payload.date)
        st = parse_strict_time(payload.start_time)
        et = parse_strict_time(payload.end_time)
    except (ValueError, TypeError) as parse_err:
        raise HTTPException(
            status_code=400,
            detail=f"Некорректный формат даты или времени: {parse_err}",
        ) from parse_err

    try:
        if payload.master_id == 0:
            intervals = await block_all_masters_time_interval(
                session=db,
                block_date=b_date,
                start_time=st,
                end_time=et,
                reason=payload.reason,
                admin_telegram_id=admin_user.telegram_id,
            )
            created_ids = [i.id for i in intervals]
            return {
                "success": True,
                "id": created_ids[0],
                "ids": created_ids,
                "master_id": 0,
                "date": b_date.strftime("%Y-%m-%d"),
                "start_time": st.strftime("%H:%M"),
                "end_time": et.strftime("%H:%M"),
                "reason": payload.reason,
            }

        interval = await block_time_interval(
            session=db,
            master_id=payload.master_id,
            block_date=b_date,
            start_time=st,
            end_time=et,
            reason=payload.reason,
            admin_telegram_id=admin_user.telegram_id,
        )
        return {
            "success": True,
            "id": interval.id,
            "master_id": interval.master_id,
            "date": interval.booking_date.strftime("%Y-%m-%d"),
            "start_time": interval.start_time.strftime("%H:%M"),
            "end_time": interval.end_time.strftime("%H:%M"),
            "reason": interval.reason,
        }
    except (DomainError, PermissionError, LookupError, ValueError) as e:
        raise handle_admin_service_error(e) from e
