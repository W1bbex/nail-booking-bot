"""Compatibility facade re-exporting master action and booking reassignment services."""
from datetime import date, datetime, time
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_reassign_service import (
    admin_reassign_booking as _admin_reassign_booking,
)
from core.booking_reassign_service import (
    client_accept_any_master as _client_accept_any_master,
)
from core.booking_reassign_service import (
    client_reassign_booking as _client_reassign_booking,
)
from core.booking_reassign_service import (
    client_reassign_booking_from_request as _client_reassign_booking_from_request,
)
from core.booking_service import BookingMutationResult, BookingRequest, MasterActionResult
from core.config import get_salon_now
from core.master_actions_service import (
    claim_booking_by_master as _claim_booking_by_master,
)
from core.master_actions_service import (
    decline_booking_by_master as _decline_booking_by_master,
)
from core.master_actions_service import (
    get_master_decline_block_reason as _get_master_decline_block_reason,
)
from core.master_actions_service import (
    is_booking_declinable_now as _is_booking_declinable_now,
)
from core.models import Booking

__all__ = [
    "admin_reassign_booking",
    "claim_booking_by_master",
    "client_accept_any_master",
    "client_reassign_booking",
    "client_reassign_booking_from_request",
    "decline_booking_by_master",
    "get_master_decline_block_reason",
    "get_salon_now",
    "is_booking_declinable_now",
]


def get_master_decline_block_reason(
    booking: Booking,
    *,
    now_salon: Optional[datetime] = None,
) -> Optional[str]:
    return _get_master_decline_block_reason(
        booking, now_salon=now_salon if now_salon is not None else get_salon_now()
    )


def is_booking_declinable_now(
    booking: Booking,
    *,
    now_salon: Optional[datetime] = None,
) -> bool:
    return _is_booking_declinable_now(
        booking, now_salon=now_salon if now_salon is not None else get_salon_now()
    )


async def claim_booking_by_master(
    session: AsyncSession,
    booking_id: int,
    master_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
    now_salon: Optional[datetime] = None,
) -> MasterActionResult:
    return await _claim_booking_by_master(
        session,
        booking_id,
        master_telegram_id,
        enqueue_outbox=enqueue_outbox,
        now_salon=now_salon if now_salon is not None else get_salon_now(),
    )


async def decline_booking_by_master(
    session: AsyncSession,
    booking_id: int,
    master_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
    expected_version: Optional[str] = None,
    now_salon: Optional[datetime] = None,
) -> MasterActionResult:
    return await _decline_booking_by_master(
        session,
        booking_id,
        master_telegram_id,
        enqueue_outbox=enqueue_outbox,
        expected_version=expected_version,
        now_salon=now_salon if now_salon is not None else get_salon_now(),
    )


async def client_accept_any_master(
    session: AsyncSession,
    booking_id: int,
    client_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
    now_salon: Optional[datetime] = None,
) -> MasterActionResult:
    return await _client_accept_any_master(
        session,
        booking_id,
        client_telegram_id,
        enqueue_outbox=enqueue_outbox,
        now_salon=now_salon if now_salon is not None else get_salon_now(),
    )


async def admin_reassign_booking(
    session: AsyncSession,
    booking_id: int,
    new_master_id: int,
    admin_telegram_id: int,
    *,
    enqueue_outbox: bool = True,
    now_salon: Optional[datetime] = None,
) -> BookingMutationResult:
    return await _admin_reassign_booking(
        session,
        booking_id,
        new_master_id,
        admin_telegram_id,
        enqueue_outbox=enqueue_outbox,
        now_salon=now_salon if now_salon is not None else get_salon_now(),
    )


async def client_reassign_booking_from_request(
    session: AsyncSession,
    booking_id: int,
    request: BookingRequest,
    *,
    enqueue_outbox: bool = True,
    now_salon: Optional[datetime] = None,
) -> BookingMutationResult:
    return await _client_reassign_booking_from_request(
        session,
        booking_id,
        request,
        enqueue_outbox=enqueue_outbox,
        now_salon=now_salon if now_salon is not None else get_salon_now(),
    )


async def client_reassign_booking(
    session: AsyncSession,
    booking_id: int,
    client_telegram_id: int,
    *,
    master_id: int,
    service_id: int,
    booking_date: date,
    start_time: time,
    client_name: str,
    client_phone: str,
    comment: Optional[str] = None,
    enqueue_outbox: bool = True,
    expected_price: Optional[float] = None,
    expected_duration_minutes: Optional[int] = None,
    now_salon: Optional[datetime] = None,
) -> BookingMutationResult:
    return await _client_reassign_booking(
        session,
        booking_id,
        client_telegram_id,
        master_id=master_id,
        service_id=service_id,
        booking_date=booking_date,
        start_time=start_time,
        client_name=client_name,
        client_phone=client_phone,
        comment=comment,
        enqueue_outbox=enqueue_outbox,
        expected_price=expected_price,
        expected_duration_minutes=expected_duration_minutes,
        now_salon=now_salon if now_salon is not None else get_salon_now(),
    )
