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


def test_keyboard_urls_have_explicit_tabs():
    from ui.keyboards import admin_main_keyboard, client_main_keyboard

    client_kb = client_main_keyboard(is_admin=True)
    hero_btn = client_kb.inline_keyboard[0][0]
    assert hero_btn.text == "Открыть кабинет"
    assert hero_btn.web_app is not None
    assert "/miniapp/" in hero_btn.web_app.url

    # Ensure duplicate "Панель администратора (Mini App)" button is removed from main menu
    admin_miniapp_btns = [b for row in client_kb.inline_keyboard for b in row if "Mini App" in (b.text or "")]
    assert len(admin_miniapp_btns) == 0

    admin_kb = admin_main_keyboard()
    admin_ma_btn = admin_kb.inline_keyboard[0][0]
    assert admin_ma_btn.web_app is not None
    assert "?tab=admin" in admin_ma_btn.web_app.url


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


def test_contact_dashboard_omits_empty_landmark_and_no_duplicate_phone():
    from core.config import settings
    from ui.dashboards import contact_dashboard

    orig_salon = dict(settings.salon)
    try:
        settings.salon["landmark"] = ""
        settings.salon["contact_telegram"] = ""
        settings.salon["admin_contact"] = ""
        settings.salon["phone"] = "+7 (999) 999-99-99"

        text = contact_dashboard()
        assert "Ориентир:" not in text
        assert "Telegram / WhatsApp:" not in text
        assert text.count("+7 (999) 999-99-99") == 1
    finally:
        settings.salon.clear()
        settings.salon.update(orig_salon)


@pytest.mark.asyncio
async def test_negative_synthetic_tg_id_does_not_generate_invalid_button_url():
    from core.models import Booking, User
    from ui.dashboards import admin_booking_card
    from ui.keyboards import admin_booking_keyboard, admin_notification_keyboard

    # 1. Keyboard checks
    kb_admin = admin_booking_keyboard(1, "pending", client_telegram_id=-123456)
    for row in kb_admin.inline_keyboard:
        for btn in row:
            if btn.url:
                assert not btn.url.startswith("tg://user?id=-")

    kb_notify = admin_notification_keyboard(1, client_telegram_id=-123456)
    for row in kb_notify.inline_keyboard:
        for btn in row:
            if btn.url:
                assert not btn.url.startswith("tg://user?id=-")

    # 2. Dashboard check
    fake_user = User(id=999, telegram_id=-123456, full_name="Тест Без ТГ", phone="+79991112233")
    fake_booking = Booking(
        id=999,
        client_user=fake_user,
        booking_date=date.today(),
        start_time=time(12, 0),
        end_time=time(13, 0),
        status="pending",
    )
    card_text = admin_booking_card(fake_booking)
    assert "tg://user?id=-" not in card_text
    assert "Не привязан" in card_text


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

    monkeypatch.setattr("handlers.admin.get_session", mock_get_session)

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


def test_admin_schedule_dashboard_counts_only_active_visits():
    from types import SimpleNamespace

    from ui.dashboards import admin_schedule_dashboard

    target_date = date.today() + timedelta(days=1)

    def _fake_booking(idx: int, status: str, start_h: int) -> SimpleNamespace:
        return SimpleNamespace(
            id=idx,
            status=status,
            start_time=time(start_h, 0),
            end_time=time(start_h + 1, 0),
            price=2000.0,
            client_name=f"Клиент {idx}",
            client_phone="+79991112233",
            comment=None,
            master=SimpleNamespace(full_name="Анна Смирнова"),
            service=SimpleNamespace(name="Маникюр", price=2000.0),
        )

    bookings = [
        _fake_booking(1, "pending", 10),
        _fake_booking(2, "confirmed", 12),
        _fake_booking(3, "completed", 14),
        _fake_booking(4, "cancelled_by_client", 16),
    ]
    rendered = admin_schedule_dashboard(bookings, target_date)
    assert "Активных визитов: 2" in rendered
    assert "Завершено и оплачено: 1" in rendered


@pytest.mark.asyncio
async def test_deactivate_master_blocked_with_pending_booking_allowed_with_confirmed(
    db_session: AsyncSession,
):
    from core.booking_service import confirm_booking, create_booking
    from core.catalog_service import toggle_master_active, update_master
    from core.config import get_salon_now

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
async def test_safe_edit_text_ignores_harmless_and_logs_unexpected_errors(caplog):
    from unittest.mock import AsyncMock, MagicMock

    from aiogram.exceptions import TelegramBadRequest

    from handlers.telegram_utils import safe_edit_text

    msg_ok = MagicMock()
    msg_ok.edit_text = AsyncMock()
    assert await safe_edit_text(msg_ok, "<b>ok</b>") is True

    msg_not_modified = MagicMock()
    msg_not_modified.edit_text = AsyncMock(
        side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: message is not modified")
    )
    with caplog.at_level("WARNING"):
        assert await safe_edit_text(msg_not_modified, "<b>same</b>") is False
    assert caplog.records == []

    msg_crash = MagicMock()
    msg_crash.edit_text = AsyncMock(side_effect=RuntimeError("network glitch"))
    with caplog.at_level("WARNING"):
        assert await safe_edit_text(msg_crash, "<b>fail</b>") is False
    assert any("network glitch" in rec.message for rec in caplog.records)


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

    from core.booking_service import cancel_booking, create_booking
    from core.config import get_salon_now
    from core.models import build_booking_version_token
    from handlers.client import cb_client_cancel_confirm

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
    from core.schedule_service import block_time_interval, build_block_fingerprint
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

    monkeypatch.setattr("handlers.admin_catalog.get_session", mock_get_session)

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


def test_clip_text_and_clamp_telegram_html_keep_valid_html_within_4096():
    from datetime import date
    from types import SimpleNamespace
    from xml.etree import ElementTree

    from ui.dashboards import admin_booking_card
    from ui.formatters import clamp_telegram_html, clip_text

    assert clip_text("Короткий", 20) == "Короткий"
    assert clip_text("Длинный текст", 8) == "Длинный…"

    raw_heavy = "<b>" + ("&<>" * 1500) + "</b>"
    clamped = clamp_telegram_html(raw_heavy, limit=4096)
    assert len(clamped) <= 4096
    ElementTree.fromstring(f"<root>{clamped}</root>")

    huge_booking = SimpleNamespace(
        id=42,
        status="pending",
        booking_date=date(2026, 12, 20),
        start_time=time(10, 0),
        end_time=time(11, 0),
        price=2500,
        master=SimpleNamespace(full_name="Анна " * 40),
        service=SimpleNamespace(name="Маникюр & уход " * 30, duration_minutes=60, price=2500),
        client_name="Клиент " * 50,
        client_phone="+79990001122",
        client_user=SimpleNamespace(telegram_id=123456),
        comment=("Очень длинный <тег> & комментарий " * 120),
    )
    rendered = admin_booking_card(huge_booking)
    assert len(rendered) <= 4096
    ElementTree.fromstring(f"<root>{rendered}</root>")


def test_admin_keyboards_paginate_beyond_page_size():
    from datetime import date
    from types import SimpleNamespace

    from ui.keyboards import admin_services_keyboard, admin_unblock_list_keyboard

    services = [
        SimpleNamespace(id=i, name=f"Услуга {i}", price=1000 + i, is_active=True)
        for i in range(1, 26)
    ]
    kb_p0 = admin_services_keyboard(services, page=0, page_size=20)
    callbacks_p0 = [btn.callback_data for row in kb_p0.inline_keyboard for btn in row]
    assert "admin_srv:1" in callbacks_p0
    assert "admin_srv:20" in callbacks_p0
    assert "admin_srv:21" not in callbacks_p0
    assert "admin:services:1" in callbacks_p0

    kb_p1 = admin_services_keyboard(services, page=1, page_size=20)
    callbacks_p1 = [btn.callback_data for row in kb_p1.inline_keyboard for btn in row]
    assert "admin_srv:21" in callbacks_p1
    assert "admin_srv:25" in callbacks_p1
    assert "admin:services:0" in callbacks_p1

    from core.schedule_service import build_block_fingerprint

    blocks = [
        SimpleNamespace(
            id=i,
            master_id=1,
            booking_date=date(2026, 12, 20),
            start_time=time(10, 0),
            end_time=time(11, 0),
            master=SimpleNamespace(full_name="Анна Иванова"),
        )
        for i in range(1, 26)
    ]
    blk_p1 = admin_unblock_list_keyboard(blocks, page=1, page_size=20)
    blk_callbacks_p1 = [btn.callback_data for row in blk_p1.inline_keyboard for btn in row]
    assert f"admin_unblock:21:{build_block_fingerprint(blocks[20])}" in blk_callbacks_p1
    assert f"admin_unblock:25:{build_block_fingerprint(blocks[24])}" in blk_callbacks_p1
    assert "admin:unblock_list:0" in blk_callbacks_p1


def test_master_assigned_card_reflects_actual_pending_vs_confirmed_status():
    from datetime import date
    from types import SimpleNamespace

    from ui.dashboards import master_assigned_card

    def _make_booking(status: str):
        return SimpleNamespace(
            id=55,
            status=status,
            booking_date=date(2026, 12, 20),
            start_time=time(11, 0),
            end_time=time(12, 0),
            price=1500,
            service=SimpleNamespace(name="Маникюр", duration_minutes=60, price=1500),
            client_name="Анна",
            client_phone="+79991112233",
            comment=None,
        )

    pending_card = master_assigned_card(_make_booking("pending"), is_auto=False)
    assert "Ожидает подтверждения администратора" in pending_card
    assert "Заказ успешно подтверждён" not in pending_card

    confirmed_card = master_assigned_card(_make_booking("confirmed"), is_auto=False)
    assert "Заказ успешно подтверждён" in confirmed_card

    auto_card = master_assigned_card(_make_booking("confirmed"), is_auto=True)
    assert "ВАМ АВТОМАТИЧЕСКИ НАЗНАЧЕН ЗАКАЗ" in auto_card


def test_format_money_preserves_kopeks_and_keeps_whole_rubles_clean():
    from decimal import Decimal
    from types import SimpleNamespace

    from ui.formatters import format_money
    from ui.keyboards import admin_services_keyboard

    assert format_money(1500) == "1 500 ₽"
    assert format_money(Decimal("2400.00")) == "2 400 ₽"
    assert format_money(Decimal("1500.50")) == "1 500,50 ₽"
    assert format_money(99.9) == "99,90 ₽"
    assert format_money(0) == "0 ₽"
    assert format_money(float("nan")) == "0 ₽"

    kb = admin_services_keyboard(
        [SimpleNamespace(id=1, name="Покрытие", price=Decimal("1500.50"), is_active=True)]
    )
    assert "1 500,50 ₽" in kb.inline_keyboard[0][0].text



def test_schedule_dashboard_expected_revenue_matches_analytics_service():
    from types import SimpleNamespace

    from core.analytics_service import calculate_schedule_stats
    from ui.dashboards import admin_schedule_dashboard

    target_date = date.today() + timedelta(days=1)

    def _row(idx: int, status: str, price: float, h: int) -> SimpleNamespace:
        return SimpleNamespace(
            id=idx,
            status=status,
            start_time=time(h, 0),
            end_time=time(h + 1, 0),
            price=price,
            client_name=f"Клиент {idx}",
            client_phone="+79991112233",
            comment=None,
            master=SimpleNamespace(full_name="Анна Смирнова"),
            service=SimpleNamespace(name="Маникюр", price=price),
        )

    bookings = [
        _row(1, "confirmed", 4900, 10),
        _row(2, "pending", 3500, 12),
        _row(3, "awaiting_client_choice", 1000, 14),
        _row(4, "cancelled_by_client", 2000, 16),
    ]
    stats = calculate_schedule_stats(bookings)
    assert stats["expected_revenue"] == 9400.0
    rendered = admin_schedule_dashboard(bookings, target_date)
    assert "Ожидаемая касса: 9 400 ₽" in rendered
