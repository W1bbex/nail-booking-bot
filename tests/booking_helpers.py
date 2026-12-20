"""Test-only convenience adapters for legacy flat service call signatures."""

from __future__ import annotations

import json
from datetime import date, datetime, time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_reassign_service import client_reassign_booking_from_request
from core.booking_service import (
    BookingMutationResult,
    BookingOptions,
    BookingRequest,
    create_booking_from_request,
)
from core.models import NotificationOutbox


async def create_booking(
    session: AsyncSession,
    client_telegram_id: int,
    client_name: str,
    client_phone: str,
    master_id: int,
    service_id: int,
    booking_date: date,
    start_time: time,
    comment: str | None = None,
    ignore_lead_time: bool = False,
    outbox_event_type: str | None = "booking_created",
    idempotency_key: str | None = None,
    idempotency_hash: str | None = None,
    auto_confirm: bool = False,
    actor_admin_id: int | None = None,
    expected_price: float | None = None,
    expected_duration_minutes: int | None = None,
) -> BookingMutationResult:
    return await create_booking_from_request(
        session,
        BookingRequest(
            client_telegram_id=client_telegram_id,
            client_name=client_name,
            client_phone=client_phone,
            master_id=master_id,
            service_id=service_id,
            booking_date=booking_date,
            start_time=start_time,
            comment=comment,
            expected_price=expected_price,
            expected_duration_minutes=expected_duration_minutes,
        ),
        BookingOptions(
            ignore_lead_time=ignore_lead_time,
            outbox_event_type=outbox_event_type,
            idempotency_key=idempotency_key,
            idempotency_hash=idempotency_hash,
            auto_confirm=auto_confirm,
            actor_admin_id=actor_admin_id,
        ),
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
    comment: str | None = None,
    enqueue_outbox: bool = True,
    expected_price: float | None = None,
    expected_duration_minutes: int | None = None,
    now_salon: datetime | None = None,
) -> BookingMutationResult:
    return await client_reassign_booking_from_request(
        session,
        booking_id,
        BookingRequest(
            client_telegram_id=client_telegram_id,
            client_name=client_name,
            client_phone=client_phone,
            master_id=master_id,
            service_id=service_id,
            booking_date=booking_date,
            start_time=start_time,
            comment=comment,
            expected_price=expected_price,
            expected_duration_minutes=expected_duration_minutes,
        ),
        enqueue_outbox=enqueue_outbox,
        now_salon=now_salon,
    )


async def enqueue_notification(
    session: AsyncSession,
    event_type: str,
    booking_id: int,
    payload: dict[str, Any] | None = None,
) -> NotificationOutbox:
    entry = NotificationOutbox(
        event_type=event_type,
        booking_id=booking_id,
        payload_json=json.dumps(payload or {}, ensure_ascii=False),
        status="pending",
    )
    session.add(entry)
    await session.commit()
    return entry
