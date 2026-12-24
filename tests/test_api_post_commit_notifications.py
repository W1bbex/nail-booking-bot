"""Behavioral tests verifying committed API responses survive post-commit notification errors."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest
from httpx import AsyncClient

from core.config import get_salon_now


def _freeze_salon_clock(monkeypatch: pytest.MonkeyPatch) -> date:
    """Pin all service and router get_salon_now() callers to 10:00 of the current salon date."""
    salon_day = get_salon_now().date()
    fixed_now = datetime.combine(salon_day, time(10, 0))
    for target in (
        "core.booking_service.get_salon_now",
        "core.slot_service.get_salon_now",
        "core.booking_reassign_service.get_salon_now",
        "core.master_actions_service.get_salon_now",
        "api.routes_client.get_salon_now",
    ):
        monkeypatch.setattr(target, lambda: fixed_now)
    return salon_day


class _ProjectionFailure:
    @property
    def master(self):
        from sqlalchemy.exc import MissingGreenlet

        raise MissingGreenlet("simulated inaccessible ORM relationship")


@pytest.mark.asyncio
async def test_create_and_reassign_succeed_when_post_commit_notification_fails(
    client: AsyncClient, db_session, monkeypatch
):
    from types import SimpleNamespace

    from sqlalchemy import select

    from api.dependencies import get_bot
    from core.master_actions_service import decline_booking_by_master
    from core.models import Booking, Master, NotificationOutbox

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    master_1_id = masters[0].id
    master_2_id = masters[1].id
    await db_session.commit()

    salon_day = _freeze_salon_clock(monkeypatch)
    target_date = (salon_day + timedelta(days=8)).isoformat()

    async def failing_notify(*_args, **_kwargs):
        raise RuntimeError("sqlite3.OperationalError: database is locked")

    monkeypatch.setattr("api.routes_client.notify_booking_created", failing_notify)

    app = client._transport.app  # type: ignore[attr-defined]
    prev_bot_override = app.dependency_overrides.get(get_bot)
    app.dependency_overrides[get_bot] = lambda: SimpleNamespace(id=1)
    try:
        res_create = await client.post(
            "/api/bookings",
            json={
                "master_id": master_1_id,
                "service_id": 1,
                "date": target_date,
                "start_time": "11:00",
                "client_name": "Ирина",
                "client_phone": "+79995550011",
            },
            headers={"X-Dev-User-Id": "999000503"},
        )
        assert res_create.status_code == 200
        booking_id = res_create.json()["booking_id"]

        dec = await decline_booking_by_master(db_session, booking_id, 301, enqueue_outbox=False)
        assert dec.ok is True

        res_reassign = await client.post(
            f"/api/bookings/{booking_id}/reassign",
            json={
                "master_id": master_2_id,
                "service_id": 1,
                "date": target_date,
                "start_time": "14:00",
                "client_name": "Ирина",
                "client_phone": "+79995550011",
            },
            headers={"X-Dev-User-Id": "999000503"},
        )
        assert res_reassign.status_code == 200
        body = res_reassign.json()
        assert body["success"] is True
        assert body["status"] == "pending"
        assert body["master"]["id"] == master_2_id

        booking = await db_session.get(Booking, booking_id)
        assert booking is not None
        assert booking.master_id == master_2_id
        assert booking.start_time == time(14, 0)

        outbox_rows = list(
            (
                await db_session.execute(
                    select(NotificationOutbox).where(
                        NotificationOutbox.booking_id == booking_id,
                        NotificationOutbox.status == "pending",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(outbox_rows) >= 2
    finally:
        if prev_bot_override is not None:
            app.dependency_overrides[get_bot] = prev_bot_override
        else:
            app.dependency_overrides.pop(get_bot, None)



@pytest.mark.asyncio
async def test_manual_booking_and_client_cancel_succeed_when_post_commit_notify_fails(
    client: AsyncClient, db_session, monkeypatch
):
    from datetime import date, timedelta
    from types import SimpleNamespace

    from api import routes_admin_bookings, routes_client
    from api.app import app
    from api.dependencies import get_bot
    from core.models import Booking

    target_date = (date.today() + timedelta(days=6)).strftime("%Y-%m-%d")

    async def broken_manual_notify(*_args, **_kwargs):
        raise RuntimeError("Lease lock failure")

    async def broken_cancel_notify(*_args, **_kwargs):
        raise RuntimeError("Cancel lease failure")

    monkeypatch.setattr(routes_admin_bookings, "notify_manual_booking_created", broken_manual_notify)
    monkeypatch.setattr(routes_client, "notify_booking_cancelled", broken_cancel_notify)

    prev_bot_override = app.dependency_overrides.get(get_bot)
    app.dependency_overrides[get_bot] = lambda: SimpleNamespace()
    try:
        res_manual = await client.post(
            "/api/admin/manual-booking",
            json={
                "master_id": 1,
                "service_id": 1,
                "date": target_date,
                "start_time": "10:00",
                "client_name": "Тест Ручной",
                "client_phone": "+79991112233",
            },
            headers={"X-Dev-User-Id": "5568814893"},
        )
        assert res_manual.status_code == 200
        manual_id = res_manual.json()["booking_id"]
        created_b = await db_session.get(Booking, manual_id)
        assert created_b is not None and created_b.status == "confirmed"

        res_client_create = await client.post(
            "/api/bookings",
            json={
                "master_id": 1,
                "service_id": 1,
                "date": target_date,
                "start_time": "12:00",
                "client_name": "Клиент Отмена",
                "client_phone": "+79995556677",
            },
            headers={"X-Dev-User-Id": "999000101"},
        )
        assert res_client_create.status_code == 200
        client_booking_id = res_client_create.json()["booking_id"]

        res_cancel = await client.post(
            f"/api/bookings/{client_booking_id}/cancel",
            headers={"X-Dev-User-Id": "999000101"},
        )
        assert res_cancel.status_code == 200
        assert res_cancel.json()["status"] == "cancelled_by_client"
    finally:
        if prev_bot_override is not None:
            app.dependency_overrides[get_bot] = prev_bot_override
        else:
            app.dependency_overrides.pop(get_bot, None)



@pytest.mark.asyncio
async def test_booking_idempotent_replay_returns_master_without_redelivery(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api.dependencies import get_bot

    notify = AsyncMock(side_effect=RuntimeError("simulated delivery error"))
    monkeypatch.setattr("api.routes_client.notify_booking_created", notify)
    app = client._transport.app  # type: ignore[attr-defined]
    monkeypatch.setitem(app.dependency_overrides, get_bot, lambda: SimpleNamespace(id=1))
    target_date = (_freeze_salon_clock(monkeypatch) + timedelta(days=8)).isoformat()
    payload = {
        "master_id": 1,
        "service_id": 1,
        "date": target_date,
        "start_time": "11:00",
        "client_name": "Test Client",
        "client_phone": "+79995550011",
    }
    headers = {"X-Dev-User-Id": "999000514", "Idempotency-Key": "replay-after-notify"}
    first = await client.post("/api/bookings", json=payload, headers=headers)
    second = await client.post("/api/bookings", json=payload, headers=headers)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert second.json()["master"]["id"] == payload["master_id"]
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_committed_booking_returns_success_when_master_projection_fails(
    client: AsyncClient, db_session, monkeypatch: pytest.MonkeyPatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api import routes_client
    from api.dependencies import get_bot
    from core.models import Booking

    load_booking = AsyncMock(return_value=_ProjectionFailure())
    monkeypatch.setattr(routes_client, "_load_post_commit_booking", load_booking)
    app = client._transport.app  # type: ignore[attr-defined]
    monkeypatch.setitem(app.dependency_overrides, get_bot, lambda: SimpleNamespace(id=1))
    target_date = (_freeze_salon_clock(monkeypatch) + timedelta(days=8)).isoformat()
    result = await client.post(
        "/api/bookings",
        json={
            "master_id": 1, "service_id": 1, "date": target_date, "start_time": "11:00",
            "client_name": "Test Client", "client_phone": "+79995550011",
        },
        headers={"X-Dev-User-Id": "999000514"},
    )
    assert result.status_code == 200
    assert result.json()["master"] is None
    assert await db_session.get(Booking, result.json()["booking_id"]) is not None
    load_booking.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_confirm_cancel_complete_succeed_when_post_commit_notify_fails(
    client: AsyncClient, db_session, monkeypatch: pytest.MonkeyPatch
):
    from datetime import datetime, time, timedelta
    from types import SimpleNamespace

    from api import routes_admin_bookings
    from api.app import app
    from api.dependencies import get_bot
    from core.config import get_salon_now
    from core.models import Booking

    target_dt = get_salon_now().date() + timedelta(days=7)
    target_date = target_dt.strftime("%Y-%m-%d")

    async def broken_notify(*_args, **_kwargs):
        raise RuntimeError("Telegram delivery failure")

    monkeypatch.setattr(routes_admin_bookings, "notify_booking_confirmed", broken_notify)
    monkeypatch.setattr(routes_admin_bookings, "notify_booking_cancelled", broken_notify)
    monkeypatch.setattr(routes_admin_bookings, "notify_booking_completed", broken_notify)

    prev_bot_override = app.dependency_overrides.get(get_bot)
    app.dependency_overrides[get_bot] = lambda: SimpleNamespace()
    try:
        r1 = await client.post(
            "/api/bookings",
            json={
                "master_id": 1,
                "service_id": 1,
                "date": target_date,
                "start_time": "10:00",
                "client_name": "Клиент Один",
                "client_phone": "+79991112201",
            },
            headers={"X-Dev-User-Id": "999000101"},
        )
        assert r1.status_code == 200
        id1 = r1.json()["booking_id"]

        r2 = await client.post(
            "/api/bookings",
            json={
                "master_id": 1,
                "service_id": 1,
                "date": target_date,
                "start_time": "14:00",
                "client_name": "Клиент Два",
                "client_phone": "+79991112202",
            },
            headers={"X-Dev-User-Id": "999000102"},
        )
        assert r2.status_code == 200
        id2 = r2.json()["booking_id"]

        admin_hdr = {"X-Dev-User-Id": "5568814893"}
        res_confirm = await client.post(f"/api/admin/bookings/{id1}/confirm", headers=admin_hdr)
        assert res_confirm.status_code == 200
        assert res_confirm.json()["status"] == "confirmed"
        b1 = await db_session.get(Booking, id1)
        assert b1 is not None and b1.status == "confirmed"

        monkeypatch.setattr(
            "core.booking_service.get_salon_now",
            lambda: datetime.combine(target_dt, time(10, 30)),
        )
        res_complete = await client.post(f"/api/admin/bookings/{id1}/complete", headers=admin_hdr)
        assert res_complete.status_code == 200
        assert res_complete.json()["status"] == "completed"
        await db_session.refresh(b1)
        assert b1.status == "completed"

        res_cancel = await client.post(f"/api/admin/bookings/{id2}/cancel", headers=admin_hdr)
        assert res_cancel.status_code == 200
        assert res_cancel.json()["status"] == "cancelled_by_admin"
        b2 = await db_session.get(Booking, id2)
        assert b2 is not None and b2.status == "cancelled_by_admin"
    finally:
        if prev_bot_override is not None:
            app.dependency_overrides[get_bot] = prev_bot_override
        else:
            app.dependency_overrides.pop(get_bot, None)



@pytest.mark.asyncio
async def test_client_cancel_notification_failure_logs_traceback_and_times_out_safely(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    import asyncio
    import logging
    from datetime import timedelta
    from types import SimpleNamespace

    from api import routes_client
    from api.app import app
    from api.dependencies import get_bot
    from core.config import get_salon_now

    target_date = (get_salon_now().date() + timedelta(days=6)).isoformat()
    r = await client.post(
        "/api/bookings",
        json={
            "master_id": 1,
            "service_id": 1,
            "date": target_date,
            "start_time": "16:00",
            "client_name": "Cancel Log",
            "client_phone": "+79991112299",
        },
        headers={"X-Dev-User-Id": "999000991"},
    )
    assert r.status_code == 200
    booking_id = r.json()["booking_id"]

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("boom cancel notify")

    monkeypatch.setattr(routes_client, "notify_booking_cancelled", _boom)
    prev_bot = app.dependency_overrides.get(get_bot)
    app.dependency_overrides[get_bot] = lambda: SimpleNamespace()
    try:
        with caplog.at_level(logging.ERROR):
            res = await client.post(
                f"/api/bookings/{booking_id}/cancel",
                headers={"X-Dev-User-Id": "999000991"},
            )
        assert res.status_code == 200
        assert any(
            rec.exc_info is not None and "boom cancel notify" in str(rec.exc_info[1])
            for rec in caplog.records
        )

        from api.dependencies import run_post_commit_notification

        async def _hang() -> None:
            await asyncio.sleep(5)

        await run_post_commit_notification(
            db=SimpleNamespace(in_transaction=lambda: False),  # type: ignore[arg-type]
            booking_id=booking_id,
            label="hang",
            deliver=_hang,
            timeout_seconds=0.05,
        )
    finally:
        if prev_bot is not None:
            app.dependency_overrides[get_bot] = prev_bot
        else:
            app.dependency_overrides.pop(get_bot, None)
