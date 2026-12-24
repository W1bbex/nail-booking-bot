from datetime import date, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.app import app


@pytest.mark.asyncio
async def test_admin_block_invalid_time_returns_400_not_500(client: AsyncClient):
    res = await client.post(
        "/api/admin/block",
        json={
            "master_id": 1,
            "date": "2026-11-05",
            "start_time": "invalid_time",
            "end_time": "14:00",
            "reason": "Тест",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res.status_code == 400
    assert "Некорректный формат" in res.json()["detail"]


@pytest.mark.asyncio
async def test_complete_booking_flow(client: AsyncClient, db_session: AsyncSession, monkeypatch):
    from datetime import datetime, time

    target_dt = date.today() + timedelta(days=5)
    target_date = target_dt.strftime("%Y-%m-%d")
    res = await client.post(
        "/api/bookings",
        json={
            "master_id": 1,
            "service_id": 2,
            "date": target_date,
            "start_time": "15:00",
            "client_name": "Анастасия",
            "client_phone": "+79998881122",
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res.status_code == 200
    booking_id = res.json()["booking_id"]

    await client.post(f"/api/admin/bookings/{booking_id}/confirm", headers={"X-Dev-User-Id": "5568814893"})

    monkeypatch.setattr("core.booking_service.get_salon_now", lambda: datetime.combine(target_dt, time(15, 30)))
    res_complete = await client.post(
        f"/api/admin/bookings/{booking_id}/complete",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_complete.status_code == 200
    assert res_complete.json()["status"] == "completed"


@pytest.mark.asyncio
async def test_unblock_interval_flow(client: AsyncClient):
    target_date = (date.today() + timedelta(days=6)).strftime("%Y-%m-%d")
    res_blk = await client.post(
        "/api/admin/block",
        json={
            "master_id": 1,
            "date": target_date,
            "start_time": "13:00",
            "end_time": "14:00",
            "reason": "Обед",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_blk.status_code == 200
    block_id = res_blk.json()["id"]

    res_unblk = await client.delete(
        f"/api/admin/block/{block_id}",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_unblk.status_code == 200
    assert res_unblk.json()["success"] is True


@pytest.mark.asyncio
async def test_admin_services_catalog_price_and_toggle(client: AsyncClient):
    res_list = await client.get("/api/admin/services", headers={"X-Dev-User-Id": "5568814893"})
    assert res_list.status_code == 200
    services = res_list.json()
    assert len(services) > 0
    target_id = services[0]["id"]
    orig_active = services[0]["is_active"]

    res_price = await client.post(
        f"/api/admin/services/{target_id}/price",
        json={"price": 3500.0},
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_price.status_code == 200
    assert res_price.json()["price"] == 3500.0

    res_toggle = await client.post(
        f"/api/admin/services/{target_id}/toggle",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_toggle.status_code == 200
    assert res_toggle.json()["is_active"] != orig_active


@pytest.mark.asyncio
async def test_admin_manual_booking_endpoint(client: AsyncClient):
    target_date = (date.today() + timedelta(days=9)).strftime("%Y-%m-%d")
    res_mb = await client.post(
        "/api/admin/manual-booking",
        json={
            "master_id": 1,
            "service_id": 1,
            "date": target_date,
            "start_time": "12:00",
            "client_name": "Виктория VIP",
            "client_phone": "+79998881122",
            "comment": "Через Mini App CRM",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_mb.status_code == 200
    data = res_mb.json()
    assert data["success"] is True
    assert data["status"] == "confirmed"

    res_sch = await client.get(
        f"/api/admin/schedule?date={target_date}",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_sch.status_code == 200
    sch_data = res_sch.json()
    assert "stats" in sch_data
    assert sch_data["stats"]["confirmed"] >= 1
    assert any(b["client_name"] == "Виктория VIP" for b in sch_data["bookings"])


def test_all_api_routes_declare_typed_openapi_response_schemas():
    spec = app.openapi()
    paths = spec["paths"]
    api_paths = [p for p in paths if p.startswith("/api/")]
    assert len(api_paths) >= 20

    missing_schema = []
    for path in api_paths:
        for method, operation in paths[path].items():
            if method.lower() not in {"get", "post", "put", "delete", "patch"}:
                continue
            resp_200 = operation.get("responses", {}).get("200", {})
            schema = resp_200.get("content", {}).get("application/json", {}).get("schema")
            if not schema:
                missing_schema.append(f"{method.upper()} {path}")

    assert missing_schema == [], f"API routes missing typed OpenAPI response schema: {missing_schema}"


@pytest.mark.asyncio
async def test_admin_bookings_pagination(client, db_session):
    from datetime import time

    from core.config import get_salon_now
    from tests.booking_helpers import create_booking

    target_date = get_salon_now().date() + timedelta(days=5)
    for i in range(5):
        await create_booking(
            session=db_session,
            client_telegram_id=777000 + i,
            client_name=f"Клиент {i}",
            client_phone=f"+7999000110{i}",
            master_id=1,
            service_id=2,
            booking_date=target_date,
            start_time=time(10 + i, 0),
        )

    res1 = await client.get("/api/admin/bookings?limit=2&offset=0", headers={"X-Dev-User-Id": "5568814893"})
    assert res1.status_code == 200
    data1 = res1.json()
    assert len(data1) == 2

    res2 = await client.get("/api/admin/bookings?limit=2&offset=2", headers={"X-Dev-User-Id": "5568814893"})
    assert res2.status_code == 200
    data2 = res2.json()
    assert len(data2) == 2

    ids1 = {b["id"] for b in data1}
    ids2 = {b["id"] for b in data2}
    assert ids1.isdisjoint(ids2)


@pytest.mark.asyncio
async def test_manual_booking_phone_normalization_and_master_notification(client, db_session, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from core.config import get_salon_now
    from core.models import Booking, Master

    m1 = await db_session.get(Master, 1)
    m1.telegram_id = 99912345
    await db_session.commit()

    mock_sent_msg = MagicMock()
    mock_sent_msg.message_id = 12345
    mock_bot = MagicMock()
    mock_bot.send_message = AsyncMock(return_value=mock_sent_msg)
    monkeypatch.setattr(app.state, "bot", mock_bot, raising=False)

    target_date = (get_salon_now().date() + timedelta(days=6)).strftime("%Y-%m-%d")

    res = await client.post(
        "/api/admin/manual-booking",
        json={
            "master_id": 1,
            "service_id": 1,
            "date": target_date,
            "start_time": "15:00",
            "client_name": "Тестовая Дарья",
            "client_phone": "+7 (999) 111-22-33",
            "comment": "Запись по звонку",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res.status_code == 200
    b_id = res.json()["booking_id"]

    b = await db_session.get(Booking, b_id)
    assert b is not None
    assert b.client_user_id != 1

    from core.models import User

    manual_user = await db_session.get(User, b.client_user_id)
    assert manual_user is not None
    assert manual_user.telegram_id < 0
    assert manual_user.phone == "+79991112233"

    # Real user sharing the same unverified phone must NOT see or cancel the manual booking
    my_bookings_res = await client.get("/api/bookings", headers={"X-Dev-User-Id": "999000101"})
    assert my_bookings_res.status_code == 200
    assert all(item["id"] != b_id for item in my_bookings_res.json())

    sent_chats = [call.kwargs.get("chat_id") or (call.args[0] if call.args else None) for call in mock_bot.send_message.call_args_list]
    assert 99912345 in sent_chats


@pytest.mark.asyncio
async def test_update_service_clears_description_on_null_payload(client):
    headers = {"X-Dev-User-Id": "5568814893"}
    created = await client.post(
        "/api/admin/services",
        json={
            "category": "Уход",
            "name": "SPA-маникюр",
            "description": "Старое описание",
            "duration_minutes": 60,
            "price": 1900,
        },
        headers=headers,
    )
    assert created.status_code == 200
    service_id = created.json()["id"]
    assert created.json()["description"] == "Старое описание"

    # Partial update without 'description' preserves existing value
    kept = await client.put(
        f"/api/admin/services/{service_id}",
        json={"name": "SPA-маникюр Pro"},
        headers=headers,
    )
    assert kept.status_code == 200
    assert kept.json()["description"] == "Старое описание"

    # Explicit null clears stored description
    cleared = await client.put(
        f"/api/admin/services/{service_id}",
        json={"description": None},
        headers=headers,
    )
    assert cleared.status_code == 200
    assert cleared.json()["description"] is None


@pytest.mark.asyncio
async def test_unblock_interval_rejects_mismatched_expected_date(client: AsyncClient):
    day_a = (date.today() + timedelta(days=7)).strftime("%Y-%m-%d")
    day_b = (date.today() + timedelta(days=8)).strftime("%Y-%m-%d")
    res_blk = await client.post(
        "/api/admin/block",
        json={
            "master_id": 1,
            "date": day_a,
            "start_time": "14:00",
            "end_time": "15:00",
            "reason": "Обучение",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_blk.status_code == 200
    block_id = res_blk.json()["id"]

    wrong_day_res = await client.delete(
        f"/api/admin/block/{block_id}?expected_date={day_b}",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert wrong_day_res.status_code == 409

    right_day_res = await client.delete(
        f"/api/admin/block/{block_id}?expected_date={day_a}",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert right_day_res.status_code == 200
    assert right_day_res.json()["success"] is True


@pytest.mark.asyncio
async def test_unblock_interval_rejects_mismatched_expected_token_on_same_date(
    client: AsyncClient, db_session
):
    from datetime import time

    from core.models import BlockedInterval

    target_day = date.today() + timedelta(days=9)
    res_blk = await client.post(
        "/api/admin/block",
        json={
            "master_id": 1,
            "date": target_day.isoformat(),
            "start_time": "10:00",
            "end_time": "11:00",
            "reason": "Первая блокировка",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_blk.status_code == 200
    reused_id = res_blk.json()["id"]

    sched_before = await client.get(
        f"/api/admin/schedule?date={target_day.isoformat()}",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert sched_before.status_code == 200
    old_token = sched_before.json()["blocked_intervals"][0]["token"]
    assert old_token

    # Simulate replacement block on the SAME date reusing the same DB row ID
    existing_blk = await db_session.get(BlockedInterval, reused_id)
    assert existing_blk is not None
    existing_blk.start_time = time(15, 0)
    existing_blk.end_time = time(16, 0)
    await db_session.commit()

    wrong_token_res = await client.delete(
        f"/api/admin/block/{reused_id}?expected_date={target_day.isoformat()}&expected_token={old_token}",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert wrong_token_res.status_code == 409
    assert await db_session.get(BlockedInterval, reused_id) is not None

    sched_after = await client.get(
        f"/api/admin/schedule?date={target_day.isoformat()}",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    new_token = sched_after.json()["blocked_intervals"][0]["token"]
    right_token_res = await client.delete(
        f"/api/admin/block/{reused_id}?expected_date={target_day.isoformat()}&expected_token={new_token}",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert right_token_res.status_code == 200
    assert await db_session.get(BlockedInterval, reused_id) is None


@pytest.mark.asyncio
async def test_admin_salon_update_rejects_stale_expected_version_and_preserves_hours(
    client: AsyncClient, tmp_path, monkeypatch
):
    import core.config as core_config

    temp_cfg = tmp_path / "config.json"
    orig_cfg = core_config.CONFIG_PATH
    orig_salon = dict(core_config.settings.salon)
    orig_booking = dict(core_config.settings.booking)
    monkeypatch.setattr(core_config, "CONFIG_PATH", temp_cfg)

    try:
        res_get = await client.get("/api/admin/salon", headers={"X-Dev-User-Id": "5568814893"})
        assert res_get.status_code == 200
        ver1 = res_get.json()["version"]
        assert ver1

        # First edit updates working hours (and gets new version)
        res_put1 = await client.put(
            "/api/admin/salon",
            json={"work_start_hour": 12, "work_end_hour": 16, "expected_version": ver1},
            headers={"X-Dev-User-Id": "5568814893"},
        )
        assert res_put1.status_code == 200
        ver2 = res_put1.json()["version"]
        assert ver2 != ver1

        # Stale editor tries updating phone with ver1 -> 409 conflict
        res_stale = await client.put(
            "/api/admin/salon",
            json={"phone": "+79991112233", "expected_version": ver1},
            headers={"X-Dev-User-Id": "5568814893"},
        )
        assert res_stale.status_code == 409

        # Fresh editor updates only phone with ver2 -> keeps 12..16 hours
        res_put2 = await client.put(
            "/api/admin/salon",
            json={"phone": "+79991112233", "expected_version": ver2},
            headers={"X-Dev-User-Id": "5568814893"},
        )
        assert res_put2.status_code == 200
        assert res_put2.json()["booking_rules"]["work_start_hour"] == 12
        assert res_put2.json()["booking_rules"]["work_end_hour"] == 16
    finally:
        core_config.settings.salon = orig_salon
        core_config.settings.booking = orig_booking
        monkeypatch.setattr(core_config, "CONFIG_PATH", orig_cfg)


@pytest.mark.asyncio
async def test_admin_toggle_service_and_master_support_idempotent_target_state(client: AsyncClient):
    res_srv_1 = await client.post(
        "/api/admin/services/1/toggle",
        json={"is_active": False},
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_srv_1.status_code == 200
    assert res_srv_1.json()["is_active"] is False

    # Repeating the same target state stays False (idempotent)
    res_srv_2 = await client.post(
        "/api/admin/services/1/toggle",
        json={"is_active": False},
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_srv_2.status_code == 200
    assert res_srv_2.json()["is_active"] is False

    res_m_1 = await client.post(
        "/api/admin/masters/1/toggle",
        json={"is_active": False},
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_m_1.status_code == 200
    assert res_m_1.json()["is_active"] is False

    res_m_2 = await client.post(
        "/api/admin/masters/1/toggle",
        json={"is_active": False},
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_m_2.status_code == 200
    assert res_m_2.json()["is_active"] is False


@pytest.mark.asyncio
async def test_admin_salon_timezone_change_does_not_rebase_db_when_config_save_fails(
    client: AsyncClient, db_session, monkeypatch: pytest.MonkeyPatch
):
    from datetime import datetime, time, timedelta

    from api import routes_admin_salon
    from core.config import get_salon_now
    from core.models import Booking
    from tests.booking_helpers import create_booking

    target_date = get_salon_now().date() + timedelta(days=4)
    created = await create_booking(
        db_session,
        999000888,
        "TZ Rollback",
        "+79990008888",
        1,
        1,
        target_date,
        time(12, 0),
        outbox_event_type=None,
    )
    booking = created.booking
    orig_deadline = datetime.combine(target_date - timedelta(days=1), time(12, 0))
    booking.assignment_deadline = orig_deadline
    booking.deadline_tz = "Europe/Moscow"
    await db_session.commit()

    def _fail_save(_data):
        raise OSError("disk full")

    monkeypatch.setattr(routes_admin_salon, "update_salon_settings", _fail_save)
    res = await client.put(
        "/api/admin/salon",
        json={"timezone": "Europe/Berlin"},
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res.status_code == 500
    refreshed = await db_session.get(Booking, booking.id)
    assert refreshed is not None
    assert refreshed.deadline_tz == "Europe/Moscow"
    assert refreshed.assignment_deadline == orig_deadline


@pytest.mark.asyncio
async def test_admin_api_schema_bounds_reject_invalid_payloads(client: AsyncClient):
    headers = {"X-Dev-User-Id": "5568814893"}
    bad_block = await client.post(
        "/api/admin/block",
        json={
            "master_id": -1,
            "date": "2026-12-30",
            "start_time": "10:00",
            "end_time": "11:00",
            "reason": "x" * 161,
        },
        headers=headers,
    )
    assert bad_block.status_code == 422

    bad_service = await client.put(
        "/api/admin/services/1",
        json={"name": "", "price": 100000000.0},
        headers=headers,
    )
    assert bad_service.status_code == 422

    bad_master = await client.put(
        "/api/admin/masters/1",
        json={"full_name": ""},
        headers=headers,
    )
    assert bad_master.status_code == 422

