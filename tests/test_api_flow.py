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
        "core.booking_assignment_service.get_salon_now",
        "api.routes_client.get_salon_now",
    ):
        monkeypatch.setattr(target, lambda: fixed_now)
    return salon_day


@pytest.mark.asyncio
async def test_full_client_and_admin_api_flow(client: AsyncClient):
    # 1. Get salon info
    res_salon = await client.get("/api/salon")
    assert res_salon.status_code == 200
    assert res_salon.json()["salon"]["name"] == "Nail Atelier"

    # 2. Get services list
    res_services = await client.get("/api/services")
    assert res_services.status_code == 200
    services = res_services.json()
    assert len(services) >= 3

    # 3. Get masters list
    res_masters = await client.get("/api/masters")
    assert res_masters.status_code == 200
    masters = res_masters.json()
    assert len(masters) >= 2

    # 4. Get available slots
    target_date = (date.today() + timedelta(days=3)).strftime("%Y-%m-%d")
    res_slots = await client.get(f"/api/slots?master_id=1&service_id=1&date={target_date}")
    assert res_slots.status_code == 200
    slots = res_slots.json()
    assert len(slots) > 0
    slot_time = slots[0]["start_time"]

    # 5. Create booking via API
    booking_payload = {
        "master_id": 1,
        "service_id": 1,
        "date": target_date,
        "start_time": slot_time,
        "client_name": "Тестовая Клиентка",
        "client_phone": "+79997778899",
        "comment": "Французский маникюр",
    }
    res_book = await client.post(
        "/api/bookings",
        json=booking_payload,
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_book.status_code == 200
    book_data = res_book.json()
    assert book_data["success"] is True
    booking_id = book_data["booking_id"]

    # 6. Check client's bookings list
    res_my = await client.get(
        "/api/bookings",
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_my.status_code == 200
    my_bookings = res_my.json()
    assert any(b["id"] == booking_id for b in my_bookings)

    # 7. Admin views schedule
    res_admin_sched = await client.get(
        f"/api/admin/schedule?date={target_date}",
        headers={"X-Dev-User-Id": "999000199"},
    )
    assert res_admin_sched.status_code == 200
    admin_sched = res_admin_sched.json()
    assert any(b["id"] == booking_id for b in admin_sched["bookings"])

    # 8. Admin confirms booking
    res_confirm = await client.post(
        f"/api/admin/bookings/{booking_id}/confirm",
        headers={"X-Dev-User-Id": "999000199"},
    )
    assert res_confirm.status_code == 200
    assert res_confirm.json()["status"] == "confirmed"

    # 9. Admin blocks an interval
    res_block = await client.post(
        "/api/admin/block",
        json={
            "master_id": 1,
            "date": target_date,
            "start_time": "18:00",
            "end_time": "19:00",
            "reason": "Дезинфекция инструмента",
        },
        headers={"X-Dev-User-Id": "999000199"},
    )
    assert res_block.status_code == 200
    assert res_block.json()["success"] is True


@pytest.mark.asyncio
async def test_any_master_booking_flow(client: AsyncClient):
    target_date = (date.today() + timedelta(days=7)).strftime("%Y-%m-%d")
    res_slots = await client.get(f"/api/slots?master_id=0&service_id=2&date={target_date}")
    assert res_slots.status_code == 200
    slots = res_slots.json()
    assert len(slots) > 0

    res_book = await client.post(
        "/api/bookings",
        json={
            "master_id": 0,
            "service_id": 2,
            "date": target_date,
            "start_time": slots[0]["start_time"],
            "client_name": "Клиент Любой",
            "client_phone": "+79991230000",
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_book.status_code == 200
    data = res_book.json()
    assert data["success"] is True
    assert data["master"] is not None
    assert data["master"]["full_name"]


@pytest.mark.asyncio
async def test_client_create_booking_api_returns_master_without_missing_greenlet(client: AsyncClient):
    target_date = (date.today() + timedelta(days=8)).strftime("%Y-%m-%d")
    res_book = await client.post(
        "/api/bookings",
        json={
            "master_id": 1,
            "service_id": 2,
            "date": target_date,
            "start_time": "15:00",
            "client_name": "Тестовый Клиент",
            "client_phone": "+79995554433",
            "comment": "Пожелания без ошибок",
        },
        headers={"X-Dev-User-Id": "999000202"},
    )
    assert res_book.status_code == 200
    data = res_book.json()
    assert data["success"] is True
    assert data["booking_id"] is not None
    assert data["master"] is not None
    assert data["master"]["id"] == 1
    assert data["master"]["full_name"] != ""


@pytest.mark.asyncio
async def test_existing_booking_duration_stays_frozen_after_service_duration_change(
    client: AsyncClient, db_session
):
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from core.catalog_service import update_service
    from core.models import Booking
    from ui.dashboards import admin_booking_card, master_order_broadcast_card
    from ui.notifications import master_claim_summary

    target_date = (date.today() + timedelta(days=5)).strftime("%Y-%m-%d")
    res_book = await client.post(
        "/api/bookings",
        json={
            "master_id": 1,
            "service_id": 3,  # Классический маникюр: 60 min (10:00 -> 11:00)
            "date": target_date,
            "start_time": "10:00",
            "client_name": "Светлана",
            "client_phone": "+79991112233",
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_book.status_code == 200
    booking_id = res_book.json()["booking_id"]

    # Admin updates service duration from 60 to 90 min later
    await update_service(db_session, service_id=3, duration_minutes=90, admin_telegram_id=5568814893)

    res_list = await client.get("/api/bookings", headers={"X-Dev-User-Id": "999000101"})
    assert res_list.status_code == 200
    items = [item for item in res_list.json() if item["id"] == booking_id]
    assert len(items) == 1
    assert items[0]["start_time"] == "10:00"
    assert items[0]["end_time"] == "11:00"
    assert items[0]["service_duration"] == 60

    loaded = (
        await db_session.execute(
            select(Booking)
            .options(selectinload(Booking.client_user), selectinload(Booking.master), selectinload(Booking.service))
            .where(Booking.id == booking_id)
        )
    ).scalar_one()
    assert "(60 мин)" in admin_booking_card(loaded)
    assert "(60 мин)" in master_order_broadcast_card(loaded)
    assert "(60 мин)" in master_claim_summary(loaded)


@pytest.mark.asyncio
@pytest.mark.parametrize("projection_fails", [False, True])
async def test_client_reassign_booking_api_endpoint(client: AsyncClient, db_session, monkeypatch, projection_fails):
    from sqlalchemy import select

    from core.booking_assignment_service import decline_booking_by_master
    from core.models import Master

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    master_1_id = masters[0].id
    master_2_id = masters[1].id
    await db_session.commit()

    target_date = (date.today() + timedelta(days=6)).strftime("%Y-%m-%d")
    res_book = await client.post(
        "/api/bookings",
        json={
            "master_id": master_1_id,
            "service_id": 1,
            "date": target_date,
            "start_time": "12:00",
            "client_name": "Алина",
            "client_phone": "+79995551122",
        },
        headers={"X-Dev-User-Id": "999000501"},
    )
    assert res_book.status_code == 200
    booking_id = res_book.json()["booking_id"]

    dec = await decline_booking_by_master(db_session, booking_id, 301, enqueue_outbox=False)
    assert dec.ok is True

    # Declined master on same slot -> 409
    bad_same = await client.post(
        f"/api/bookings/{booking_id}/reassign",
        json={
            "master_id": master_1_id,
            "service_id": 1,
            "date": target_date,
            "start_time": "12:00",
            "client_name": "Алина",
            "client_phone": "+79995551122",
        },
        headers={"X-Dev-User-Id": "999000501"},
    )
    assert bad_same.status_code == 409

    # Foreign user -> 403
    foreign = await client.post(
        f"/api/bookings/{booking_id}/reassign",
        json={
            "master_id": master_2_id,
            "service_id": 1,
            "date": target_date,
            "start_time": "12:00",
            "client_name": "Алина",
            "client_phone": "+79995551122",
        },
        headers={"X-Dev-User-Id": "999000999"},
    )
    assert foreign.status_code == 403

    # Another master on same slot -> 200, updates same booking
    if projection_fails:
        from unittest.mock import AsyncMock

        monkeypatch.setattr("api.routes_client._load_post_commit_booking", AsyncMock(return_value=_ProjectionFailure()))
    ok_res = await client.post(
        f"/api/bookings/{booking_id}/reassign",
        json={
            "master_id": master_2_id,
            "service_id": 1,
            "date": target_date,
            "start_time": "12:00",
            "client_name": "Алина",
            "client_phone": "+79995551122",
        },
        headers={"X-Dev-User-Id": "999000501"},
    )
    assert ok_res.status_code == 200
    body = ok_res.json()
    assert body["booking_id"] == booking_id
    assert body["status"] == "pending"
    if projection_fails:
        assert body["master"] is None
    else:
        assert body["master"]["id"] == master_2_id

    # Reassigning again when status is no longer awaiting_client_choice -> 400
    repeat = await client.post(
        f"/api/bookings/{booking_id}/reassign",
        json={
            "master_id": master_2_id,
            "service_id": 1,
            "date": target_date,
            "start_time": "13:00",
            "client_name": "Алина",
            "client_phone": "+79995551122",
        },
        headers={"X-Dev-User-Id": "999000501"},
    )
    assert repeat.status_code == 400


@pytest.mark.asyncio
async def test_client_bookings_list_exposes_server_cancel_availability(
    client: AsyncClient, db_session, monkeypatch
):
    from datetime import datetime, time

    from core.booking_service import create_booking
    from core.config import get_salon_now

    base_day = get_salon_now().date() + timedelta(days=2)
    far_date = get_salon_now().date() + timedelta(days=5)
    monkeypatch.setattr(
        "core.booking_service.get_salon_now",
        lambda: datetime.combine(base_day, time(10, 0)),
    )
    monkeypatch.setattr(
        "core.slot_service.get_salon_now",
        lambda: datetime.combine(base_day, time(10, 0)),
    )

    soon_booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000601,
            client_name="Скоро Визит",
            client_phone="+79996010101",
            master_id=1,
            service_id=1,
            booking_date=base_day,
            start_time=time(11, 0),
            outbox_event_type=None,
        )
    ).booking
    far_booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000601,
            client_name="Будущий Визит",
            client_phone="+79996010101",
            master_id=2,
            service_id=1,
            booking_date=far_date,
            start_time=time(16, 0),
            outbox_event_type=None,
        )
    ).booking

    monkeypatch.setattr(
        "api.routes_client.get_salon_now",
        lambda: datetime.combine(base_day, time(10, 15)),
    )
    res = await client.get("/api/bookings", headers={"X-Dev-User-Id": "999000601"})
    assert res.status_code == 200
    by_id = {item["id"]: item for item in res.json()}
    assert by_id[soon_booking.id]["can_cancel"] is False
    assert "позднее" in (by_id[soon_booking.id]["cancel_disabled_reason"] or "")
    assert by_id[far_booking.id]["can_cancel"] is True
    assert by_id[far_booking.id]["cancel_disabled_reason"] is None


@pytest.mark.asyncio
async def test_reassign_slots_and_any_master_respect_old_booking_and_declined_masters(
    client: AsyncClient, db_session, monkeypatch
):
    from sqlalchemy import select

    from core.booking_assignment_service import decline_booking_by_master
    from core.models import Master

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    assert len(masters) >= 2
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    salon_day = _freeze_salon_clock(monkeypatch)
    target_date = salon_day + timedelta(days=6)

    res_book = await client.post(
        "/api/bookings",
        json={
            "master_id": masters[0].id,
            "service_id": 1,
            "date": target_date.isoformat(),
            "start_time": "10:00",
            "client_name": "Алина",
            "client_phone": "+79995551122",
        },
        headers={"X-Dev-User-Id": "999000501"},
    )
    assert res_book.status_code == 200
    booking_id = res_book.json()["booking_id"]

    dec = await decline_booking_by_master(db_session, booking_id, 301, enqueue_outbox=False)
    assert dec.ok is True

    # Overlapping slot 10:30 for same master 0 is available when reassign_booking_id is supplied,
    # whereas original 10:00 is blocked for declined master 0
    res_slots_m0 = await client.get(
        f"/api/slots?master_id={masters[0].id}&service_id=1&date={target_date.isoformat()}"
        f"&include_unavailable=true&reassign_booking_id={booking_id}",
        headers={"X-Dev-User-Id": "999000501"},
    )
    assert res_slots_m0.status_code == 200
    m0_by_time = {s["start_time"]: s for s in res_slots_m0.json()}
    assert m0_by_time["10:00"]["available"] is False
    assert m0_by_time["10:30"]["available"] is True

    # Foreign user cannot inspect slots with another user's reassign_booking_id
    res_foreign = await client.get(
        f"/api/slots?master_id={masters[0].id}&service_id=1&date={target_date.isoformat()}"
        f"&reassign_booking_id={booking_id}",
        headers={"X-Dev-User-Id": "999000999"},
    )
    assert res_foreign.status_code == 403

    # Reassign via "any master" (master_id=0) on overlapping slot 10:30 succeeds
    res_reassign_any = await client.post(
        f"/api/bookings/{booking_id}/reassign",
        json={
            "master_id": 0,
            "service_id": 1,
            "date": target_date.isoformat(),
            "start_time": "10:30",
            "client_name": "Алина",
            "client_phone": "+79995551122",
        },
        headers={"X-Dev-User-Id": "999000501"},
    )
    assert res_reassign_any.status_code == 200
    assert res_reassign_any.json()["status"] == "pending"


@pytest.mark.asyncio
async def test_booking_and_reassign_reject_stale_service_offer_mismatch(
    client: AsyncClient, db_session, monkeypatch
):
    from sqlalchemy import select

    from core.booking_assignment_service import decline_booking_by_master
    from core.models import Master, Service

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    master_1_id = masters[0].id
    master_2_id = masters[1].id
    service = (await db_session.execute(select(Service).where(Service.id == 1))).scalar_one()
    orig_price = float(service.price)
    orig_dur = int(service.duration_minutes)
    await db_session.commit()

    salon_day = _freeze_salon_clock(monkeypatch)
    target_date = (salon_day + timedelta(days=7)).isoformat()

    bad_price = await client.post(
        "/api/bookings",
        json={
            "master_id": master_1_id,
            "service_id": 1,
            "date": target_date,
            "start_time": "12:00",
            "client_name": "Алина",
            "client_phone": "+79995551122",
            "expected_price": orig_price + 500,
            "expected_duration_minutes": orig_dur,
        },
        headers={"X-Dev-User-Id": "999000502"},
    )
    assert bad_price.status_code == 409

    ok_book = await client.post(
        "/api/bookings",
        json={
            "master_id": master_1_id,
            "service_id": 1,
            "date": target_date,
            "start_time": "12:00",
            "client_name": "Алина",
            "client_phone": "+79995551122",
            "expected_price": orig_price,
            "expected_duration_minutes": orig_dur,
        },
        headers={"X-Dev-User-Id": "999000502"},
    )
    assert ok_book.status_code == 200
    booking_id = ok_book.json()["booking_id"]

    dec = await decline_booking_by_master(db_session, booking_id, 301, enqueue_outbox=False)
    assert dec.ok is True

    bad_dur_reassign = await client.post(
        f"/api/bookings/{booking_id}/reassign",
        json={
            "master_id": master_2_id,
            "service_id": 1,
            "date": target_date,
            "start_time": "12:00",
            "client_name": "Алина",
            "client_phone": "+79995551122",
            "expected_price": orig_price,
            "expected_duration_minutes": orig_dur + 30,
        },
        headers={"X-Dev-User-Id": "999000502"},
    )
    assert bad_dur_reassign.status_code == 409


@pytest.mark.asyncio
async def test_create_and_reassign_succeed_when_post_commit_notification_fails(
    client: AsyncClient, db_session, monkeypatch
):
    from types import SimpleNamespace

    from sqlalchemy import select

    from api.dependencies import get_bot
    from core.booking_assignment_service import decline_booking_by_master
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


class _ProjectionFailure:
    @property
    def master(self):
        from sqlalchemy.exc import MissingGreenlet

        raise MissingGreenlet("simulated inaccessible ORM relationship")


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

