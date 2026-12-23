"""Behavioral tests for uncovered client API branches (errors, idempotency, reassign slots)."""

from __future__ import annotations

from datetime import time, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_salon_now
from core.models import Master
from tests.booking_helpers import create_booking


@pytest.mark.asyncio
async def test_client_slots_validation_and_reassign_guards(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    # Bad date format returns 400
    bad = await client.get("/api/slots?master_id=1&service_id=2&date=not-a-date")
    assert bad.status_code == 400

    target_date = get_salon_now().date() + timedelta(days=3)
    # Non-existent reassign booking returns 404
    missing = await client.get(
        f"/api/slots?master_id=1&service_id=2&date={target_date.isoformat()}&reassign_booking_id=999999",
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert missing.status_code == 404

    booking = (
        await create_booking(
            db_session, 999000101, "Slot Owner", "+79990006611", 1, 2, target_date, time(11, 0)
        )
    ).booking

    # Another user cannot inspect reassign slots -> 403
    foreign = await client.get(
        f"/api/slots?master_id=1&service_id=2&date={target_date.isoformat()}&reassign_booking_id={booking.id}",
        headers={"X-Dev-User-Id": "999000999"},
    )
    assert foreign.status_code == 403

    # Booking not in awaiting_client_choice -> 400
    wrong_status = await client.get(
        f"/api/slots?master_id=1&service_id=2&date={target_date.isoformat()}&reassign_booking_id={booking.id}",
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert wrong_status.status_code == 400

    # Expired reassign deadline -> 400
    booking.status = "awaiting_client_choice"
    booking.client_reassign_deadline = get_salon_now() - timedelta(minutes=5)
    await db_session.commit()
    expired = await client.get(
        f"/api/slots?master_id=1&service_id=2&date={target_date.isoformat()}&reassign_booking_id={booking.id}",
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert expired.status_code == 400


@pytest.mark.asyncio
async def test_client_booking_create_idempotent_replay_and_cancel_errors(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    target_date = (get_salon_now().date() + timedelta(days=4)).isoformat()
    payload = {
        "master_id": 1,
        "service_id": 2,
        "date": target_date,
        "start_time": "12:00",
        "client_name": "Idem Client",
        "client_phone": "+79990007722",
    }
    headers = {"X-Dev-User-Id": "999000201", "Idempotency-Key": "idem-key-stage4-001"}

    first = await client.post("/api/bookings", json=payload, headers=headers)
    assert first.status_code == 200
    booking_id = first.json()["booking_id"]

    replay = await client.post("/api/bookings", json=payload, headers=headers)
    assert replay.status_code == 200
    assert replay.json()["booking_id"] == booking_id

    # Listing own bookings returns the created visit
    mine = await client.get("/api/bookings", headers={"X-Dev-User-Id": "999000201"})
    assert mine.status_code == 200
    assert any(item["id"] == booking_id for item in mine.json())

    # Cancel errors: missing (404), foreign user (403), valid cancel (200), repeat (400)
    assert (
        await client.post("/api/bookings/999999/cancel", headers={"X-Dev-User-Id": "999000201"})
    ).status_code == 404
    assert (
        await client.post(f"/api/bookings/{booking_id}/cancel", headers={"X-Dev-User-Id": "999000299"})
    ).status_code == 403
    ok_cancel = await client.post(
        f"/api/bookings/{booking_id}/cancel", headers={"X-Dev-User-Id": "999000201"}
    )
    assert ok_cancel.status_code == 200
    assert (
        await client.post(f"/api/bookings/{booking_id}/cancel", headers={"X-Dev-User-Id": "999000201"})
    ).status_code == 400


@pytest.mark.asyncio
async def test_client_reassign_endpoint_status_mapping(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    target_date = get_salon_now().date() + timedelta(days=5)
    booking = (
        await create_booking(
            db_session, 999000301, "Reassign Client", "+79990008833", masters[0].id, 2, target_date, time(14, 0)
        )
    ).booking
    booking_id = booking.id
    booking.status = "awaiting_client_choice"
    booking.declined_master_ids = str(masters[0].id)
    booking.client_reassign_deadline = get_salon_now() + timedelta(minutes=30)
    second_master_id = masters[1].id
    await db_session.commit()

    payload = {
        "master_id": second_master_id,
        "service_id": 2,
        "date": target_date.isoformat(),
        "start_time": "14:00",
        "client_name": "Reassign Client",
        "client_phone": "+79990008833",
    }

    # Missing -> 404, wrong owner -> 403
    assert (
        await client.post("/api/bookings/999999/reassign", json=payload, headers={"X-Dev-User-Id": "999000301"})
    ).status_code == 404
    assert (
        await client.post(
            f"/api/bookings/{booking_id}/reassign", json=payload, headers={"X-Dev-User-Id": "999000399"}
        )
    ).status_code == 403

    # Valid reassign -> 200
    ok = await client.post(
        f"/api/bookings/{booking_id}/reassign", json=payload, headers={"X-Dev-User-Id": "999000301"}
    )
    assert ok.status_code == 200
    assert ok.json()["master"]["id"] == second_master_id


@pytest.mark.asyncio
async def test_slots_reassign_rejects_proxied_external_headers_in_dev_mode(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.config import settings

    monkeypatch.setattr(settings, "bot_token", "987654321:RealLookingBotTokenSecret")
    target_date = (get_salon_now().date() + timedelta(days=5)).isoformat()
    booking = (
        await create_booking(
            db_session,
            999000302,
            "Proxy Client",
            "+79990008844",
            1,
            2,
            get_salon_now().date() + timedelta(days=5),
            time(12, 0),
        )
    ).booking
    booking.status = "awaiting_client_choice"
    booking.client_reassign_deadline = get_salon_now() + timedelta(minutes=30)
    await db_session.commit()

    for headers in (
        {"X-Dev-User-Id": "999000302", "X-Forwarded-For": "203.0.113.10"},
        {"X-Dev-User-Id": "999000302", "X-Real-IP": "203.0.113.10"},
    ):
        resp = await client.get(
            f"/api/slots?master_id=1&service_id=2&date={target_date}&reassign_booking_id={booking.id}",
            headers=headers,
        )
        assert resp.status_code == 401

