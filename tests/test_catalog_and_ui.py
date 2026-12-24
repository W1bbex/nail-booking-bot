from datetime import date, time, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
async def test_admin_masters_crud_and_toggle(client: AsyncClient):
    # 1. Create master
    res_create = await client.post(
        "/api/admin/masters",
        json={
            "full_name": "Мария Свечникова",
            "specialization": "Мастер аэрографии и японского маникюра",
            "experience_years": 6,
            "is_active": True,
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_create.status_code == 200
    master_data = res_create.json()
    assert master_data["success"] is True
    master_id = master_data["id"]
    assert master_data["full_name"] == "Мария Свечникова"
    assert master_data["experience_years"] == 6

    # 2. List masters
    res_list = await client.get(
        "/api/admin/masters",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_list.status_code == 200
    masters = res_list.json()
    found = next((m for m in masters if m["id"] == master_id), None)
    assert found is not None
    assert found["specialization"] == "Мастер аэрографии и японского маникюра"

    # 3. Update master
    res_update = await client.put(
        f"/api/admin/masters/{master_id}",
        json={
            "full_name": "Мария Свечникова (Топ)",
            "experience_years": 7,
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_update.status_code == 200
    assert res_update.json()["full_name"] == "Мария Свечникова (Топ)"
    assert res_update.json()["experience_years"] == 7

    # 4. Toggle master active
    res_toggle = await client.post(
        f"/api/admin/masters/{master_id}/toggle",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_toggle.status_code == 200
    assert res_toggle.json()["is_active"] is False


@pytest.mark.asyncio
async def test_admin_services_crud(client: AsyncClient):
    # 1. Create new service
    res_create = await client.post(
        "/api/admin/services",
        json={
            "category": "VIP-Уход",
            "name": "Японский эко-глянцевание ногтей",
            "description": "Лечебная полировка натуральной минеральной пастой Masura",
            "duration_minutes": 50,
            "price": 2800.0,
            "is_active": True,
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_create.status_code == 200
    svc_data = res_create.json()
    svc_id = svc_data["id"]
    assert svc_data["category"] == "VIP-Уход"
    assert svc_data["name"] == "Японский эко-глянцевание ногтей"
    assert svc_data["price"] == 2800.0

    # 2. Update service (edit description and price)
    res_update = await client.put(
        f"/api/admin/services/{svc_id}",
        json={
            "description": "Обновленное описание процедуры с питательной сывороткой",
            "price": 3100.0,
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_update.status_code == 200
    assert res_update.json()["price"] == 3100.0
    assert "питательной сывороткой" in res_update.json()["description"]


@pytest.mark.asyncio
async def test_admin_salon_settings_update(client: AsyncClient, tmp_path, monkeypatch):
    import json

    from core import config
    from core.config import settings

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"salon": dict(settings.salon)}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(settings, "salon", dict(settings.salon))

    # 1. Update salon settings
    res_update = await client.put(
        "/api/admin/salon",
        json={
            "address": "г. Москва, ул. Большая Дмитровка, д. 12, стр. 1, этаж 3",
            "working_hours": "Ежедневно с 09:00 до 22:00",
            "phone": "+7 (999) 000-11-22",
            "description": "Флагманская студия ногтевого сервиса премиум-класса",
            "contact_telegram": "@atelier_support",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_update.status_code == 200
    data = res_update.json()
    assert data["success"] is True
    assert data["salon"]["address"] == "г. Москва, ул. Большая Дмитровка, д. 12, стр. 1, этаж 3"
    assert data["salon"]["working_hours"] == "Ежедневно с 09:00 до 22:00"

    # 2. Check public client endpoint reflects changes
    res_client = await client.get("/api/salon")
    assert res_client.status_code == 200
    client_salon = res_client.json()["salon"]
    assert client_salon["address"] == "г. Москва, ул. Большая Дмитровка, д. 12, стр. 1, этаж 3"
    assert client_salon["phone"] == "+7 (999) 000-11-22"


@pytest.mark.asyncio
async def test_idempotent_confirm_and_live_bot_card_sync(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    from unittest.mock import AsyncMock, MagicMock

    from api.app import app

    mock_bot = MagicMock()
    sent_msg = MagicMock()
    sent_msg.message_id = 777888
    mock_bot.send_message = AsyncMock(return_value=sent_msg)
    mock_bot.edit_message_text = AsyncMock()
    monkeypatch.setattr(app.state, "bot", mock_bot, raising=False)

    target_date = (date.today() + timedelta(days=10)).strftime("%Y-%m-%d")

    # 1. Create booking via API (records message_id=777888 in booking_messages)
    res_book = await client.post(
        "/api/bookings",
        json={
            "master_id": 1,
            "service_id": 2,
            "date": target_date,
            "start_time": "11:00",
            "client_name": "София",
            "client_phone": "+79991110099",
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_book.status_code == 200
    booking_id = res_book.json()["booking_id"]

    # 2. Confirm via Mini App Admin API -> must edit tracked Telegram message!
    res_conf1 = await client.post(
        f"/api/admin/bookings/{booking_id}/confirm",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_conf1.status_code == 200
    assert res_conf1.json()["status"] == "confirmed"
    assert mock_bot.edit_message_text.called, "Confirming in Mini App must sync Telegram bot card"
    edit_kwargs = mock_bot.edit_message_text.call_args.kwargs
    assert edit_kwargs["message_id"] == 777888
    assert "подтверждена" in edit_kwargs["text"]

    # 3. Confirm a second time (idempotency check — no ValueError!)
    res_conf2 = await client.post(
        f"/api/admin/bookings/{booking_id}/confirm",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_conf2.status_code == 200
    assert res_conf2.json()["status"] == "confirmed"


@pytest.mark.asyncio
async def test_block_interval_rejects_past_and_duplicates(client: AsyncClient):
    yesterday = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
    future_date = (date.today() + timedelta(days=11)).strftime("%Y-%m-%d")

    # 1. Past date must be rejected
    res_past = await client.post(
        "/api/admin/block",
        json={
            "master_id": 1,
            "date": yesterday,
            "start_time": "13:00",
            "end_time": "14:00",
            "reason": "Обед",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_past.status_code == 400
    assert "прошедш" in res_past.json()["detail"].lower()

    # 2. First block on future_date succeeds
    res_ok = await client.post(
        "/api/admin/block",
        json={
            "master_id": 1,
            "date": future_date,
            "start_time": "13:00",
            "end_time": "14:00",
            "reason": "Обед",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_ok.status_code == 200

    # 3. Duplicate / overlapping block for same master & date must be rejected!
    res_dup = await client.post(
        "/api/admin/block",
        json={
            "master_id": 1,
            "date": future_date,
            "start_time": "13:00",
            "end_time": "14:00",
            "reason": "Обед дубль",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_dup.status_code == 400
    assert "уже установлен перерыв" in res_dup.json()["detail"].lower()


@pytest.mark.asyncio
async def test_delete_master_and_service_archives_cleanly(client: AsyncClient):
    # 1. Create a temporary master and delete them
    res_m = await client.post(
        "/api/admin/masters",
        json={
            "full_name": "Временный Мастер",
            "specialization": "Тест",
            "experience_years": 2,
            "telegram_username": "@megausername1",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_m.status_code == 200
    m_id = res_m.json()["id"]
    assert res_m.json()["telegram_username"] == "megausername1"

    res_del_m = await client.delete(
        f"/api/admin/masters/{m_id}",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_del_m.status_code == 200

    # Verify deleted master is no longer in /api/admin/masters or /api/masters
    admin_masters = (await client.get("/api/admin/masters", headers={"X-Dev-User-Id": "5568814893"})).json()
    assert all(m["id"] != m_id for m in admin_masters)

    # 2. Create a temporary service and delete it
    res_s = await client.post(
        "/api/admin/services",
        json={
            "category": "Тест",
            "name": "Временная услуга",
            "duration_minutes": 30,
            "price": 900.0,
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_s.status_code == 200
    s_id = res_s.json()["id"]

    res_del_s = await client.delete(
        f"/api/admin/services/{s_id}",
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_del_s.status_code == 200
    admin_services = (await client.get("/api/admin/services", headers={"X-Dev-User-Id": "5568814893"})).json()
    assert all(s["id"] != s_id for s in admin_services)


@pytest.mark.asyncio
async def test_slots_include_unavailable_and_load_balancing(client: AsyncClient):
    target_date = (date.today() + timedelta(days=12)).strftime("%Y-%m-%d")

    # Block 13:00-14:00 for master 1
    await client.post(
        "/api/admin/block",
        json={
            "master_id": 1,
            "date": target_date,
            "start_time": "13:00",
            "end_time": "14:00",
            "reason": "Перерыв",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )

    # Request slots with include_unavailable=true for master 1
    res_slots = await client.get(
        f"/api/slots?master_id=1&service_id=2&date={target_date}&include_unavailable=true"
    )
    assert res_slots.status_code == 200
    slots = res_slots.json()
    slot_1300 = next((s for s in slots if s["start_time"] == "13:00"), None)
    assert slot_1300 is not None
    assert slot_1300["available"] is False
    assert slot_1300["reason"] == "break"

    # Book "Любой мастер" (master_id=0) at 13:00 -> must NOT assign Master 1 (who is on break)!
    res_any = await client.post(
        "/api/bookings",
        json={
            "master_id": 0,
            "service_id": 2,
            "date": target_date,
            "start_time": "13:00",
            "client_name": "Проверка Баланса",
            "client_phone": "+79990009988",
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_any.status_code == 200
    assigned_master = res_any.json()["master"]
    assert assigned_master["id"] != 1, "Master on break must never be assigned by 'Any master'!"


@pytest.mark.asyncio
async def test_backup_closes_source_on_dest_error(tmp_path, monkeypatch):
    import sqlite3

    from core.backup import backup_sqlite_database
    db = tmp_path / "test.db"
    db.write_bytes(b"SQLite format 3\x00")

    orig_connect = sqlite3.connect
    calls = []
    def mock_connect(path, *args, **kwargs):
        if "studio_" in str(path):
            raise OSError("destination access error")
        conn = orig_connect(path, *args, **kwargs)
        calls.append((path, conn))
        return conn

    monkeypatch.setattr(sqlite3, "connect", mock_connect)
    res = backup_sqlite_database(db_path=db, backup_dir=tmp_path / "backups")
    assert res is None
    # Verify src_conn was closed despite dest_conn error
    for _path, conn in calls:
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            conn.execute("SELECT 1")


def test_cors_headers_contain_standard_web_headers():
    from starlette.middleware.cors import CORSMiddleware

    from api.app import app
    for middleware in app.user_middleware:
        if middleware.cls is CORSMiddleware:
            headers = middleware.kwargs.get("allow_headers", [])
            assert "Accept" in headers
            assert "Accept-Language" in headers
            break
    else:
        pytest.fail("CORSMiddleware not found")


@pytest.mark.asyncio
async def test_dev_mode_blocked_when_external_x_forwarded_for_present(client: AsyncClient, monkeypatch):
    from core.config import settings
    monkeypatch.setattr(settings, "bot_token", "987654321:ValidLookingBotTokenSecret")
    res = await client.get(
        "/api/me",
        headers={
            "X-Dev-User-Id": "5568814893",
            "X-Forwarded-For": "203.0.113.50",
        },
    )
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_admin_booking_cmd_with_botname_suffix(db_session, monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    from handlers.admin import handle_booking_id_cmd

    @asynccontextmanager
    async def mock_get_session():
        yield db_session

    monkeypatch.setattr("handlers.admin_bookings.get_session", mock_get_session)

    msg = MagicMock()
    msg.text = "/booking_999@salon_booking_bot"
    msg.from_user.id = 5568814893
    msg.answer = AsyncMock()

    await handle_booking_id_cmd(msg)
    msg.answer.assert_called_once()
    assert "999 не найдена" in msg.answer.call_args[0][0]


@pytest.mark.asyncio
async def test_bind_master_by_telegram_refuses_hijack_of_already_bound_master(db_session):
    from sqlalchemy import select

    from core.exceptions import BookingConflictError
    from core.master_binding_service import (
        bind_master_by_invite_token,
        create_master_bind_invite,
        find_pending_username_bind_candidate,
    )
    from core.models import Master, User

    master = Master(
        full_name="Анна Смирнова",
        specialization="Маникюр",
        experience_years=3,
        telegram_username="@anna_master",
        telegram_id=111222333,
        is_active=True,
    )
    db_session.add(master)
    await db_session.commit()

    assert await find_pending_username_bind_candidate(db_session, 999000111, "anna_master") is None

    invite = await create_master_bind_invite(db_session, master.id)
    with pytest.raises(BookingConflictError):
        await bind_master_by_invite_token(db_session, telegram_id=999000111, raw_token=invite.token)

    await db_session.refresh(master)
    assert master.telegram_id == 111222333

    user_res = await db_session.execute(select(User).where(User.telegram_id == 999000111))
    assert user_res.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_deactivate_master_blocked_with_pending_booking_allowed_with_confirmed(
    db_session: AsyncSession,
):
    from core.booking_service import confirm_booking
    from core.catalog_service import toggle_master_active, update_master
    from core.config import get_salon_now
    from tests.booking_helpers import create_booking

    target_date = get_salon_now().date() + timedelta(days=4)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Марина",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(11, 0),
        )
    ).booking
    booking_id = booking.id
    assert booking.status == "pending"

    with pytest.raises(ValueError, match="неподтверждённая запись"):
        await toggle_master_active(db_session, 1, admin_telegram_id=5568814893)

    with pytest.raises(ValueError, match="неподтверждённая запись"):
        await update_master(db_session, 1, is_active=False, admin_telegram_id=5568814893)

    # Once confirmed, deactivating master for new online bookings is allowed
    await confirm_booking(db_session, booking_id, 5568814893)
    deactivated = await toggle_master_active(db_session, 1, admin_telegram_id=5568814893)
    assert deactivated.is_active is False

    # Re-activating works too
    reactivated = await update_master(db_session, 1, is_active=True, admin_telegram_id=5568814893)
    assert reactivated.is_active is True


@pytest.mark.asyncio
async def test_cmd_start_resolves_master_by_telegram_id_without_username(db_session, monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    from core.models import Master
    from handlers.client import handle_start

    master = Master(
        full_name="Светлана Мастер",
        specialization="Дизайн",
        experience_years=4,
        telegram_id=987654321,
        telegram_username=None,
        is_active=True,
    )
    db_session.add(master)
    await db_session.commit()

    @asynccontextmanager
    async def mock_get_session():
        yield db_session

    monkeypatch.setattr("handlers.client.get_session", mock_get_session)

    msg = MagicMock()
    msg.from_user.id = 987654321
    msg.from_user.username = None
    msg.answer = AsyncMock()

    await handle_start(msg)
    msg.answer.assert_called_once()
    assert "СВЕТЛАНА МАСТЕР" in msg.answer.call_args[0][0]


@pytest.mark.asyncio
async def test_client_cancellation_debounce_handles_already_cancelled_gracefully(db_session, monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    from core.booking_service import cancel_booking
    from core.config import get_salon_now
    from core.models import build_booking_version_token
    from handlers.client import cb_client_cancel_confirm
    from tests.booking_helpers import create_booking

    target_date = get_salon_now().date() + timedelta(days=2)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Тестовая Дарья",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(12, 0),
        )
    ).booking
    await cancel_booking(db_session, booking.id, 999000101)

    @asynccontextmanager
    async def mock_get_session():
        yield db_session

    monkeypatch.setattr("handlers.client.get_session", mock_get_session)

    call = MagicMock()
    call.data = f"client_cancel:{booking.id}:{build_booking_version_token(booking)}:confirm"
    call.from_user.id = 999000101
    call.message.edit_text = AsyncMock()
    call.answer = AsyncMock()
    call.bot = None

    await cb_client_cancel_confirm(call)

    call.answer.assert_called_with("Запись уже отменена")
    call.message.edit_text.assert_called_once()
    assert "уже была отменена ранее" in call.message.edit_text.call_args[0][0]


@pytest.mark.asyncio
async def test_admin_unblock_cmd_with_botname_suffix(db_session, monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    from core.config import get_salon_now
    from core.models import build_block_fingerprint
    from core.schedule_service import block_time_interval
    from handlers.admin_catalog import handle_unblock_id_cmd

    target_date = get_salon_now().date() + timedelta(days=3)
    block = await block_time_interval(
        session=db_session,
        master_id=1,
        block_date=target_date,
        start_time=time(10, 0),
        end_time=time(11, 0),
        reason="Перерыв",
        admin_telegram_id=5568814893,
    )

    @asynccontextmanager
    async def mock_get_session():
        yield db_session

    monkeypatch.setattr("handlers.admin_blocks.get_session", mock_get_session)

    msg = MagicMock()
    msg.text = f"/unblock_{block.id}@my_salon_bot"
    msg.from_user.id = 5568814893
    msg.answer = AsyncMock()

    await handle_unblock_id_cmd(msg)
    msg.answer.assert_called_once()
    prompt_text = msg.answer.call_args[0][0]
    assert f"#{block.id}?" in prompt_text
    assert "Перерыв" in prompt_text
    reply_markup = msg.answer.call_args.kwargs["reply_markup"]
    expected_cb = f"admin_unblock:{block.id}:{build_block_fingerprint(block)}:confirm"
    assert any(btn.callback_data == expected_cb for row in reply_markup.inline_keyboard for btn in row)
