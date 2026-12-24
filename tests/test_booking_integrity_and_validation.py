import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.app import app, handle_lookup_error, handle_value_error
from core.booking_guards import is_active_slot_integrity_error
from core.config import settings
from core.database import _run_alembic_upgrade, get_db
from core.exceptions import BookingConflictError, EntityNotFoundError
from core.models import Booking, Master, NotificationOutbox
from notifiers.outbox_worker import process_notification_outbox
from tests.booking_helpers import create_booking


@pytest.mark.asyncio
async def test_any_master_duplicate_booking_blocked_and_idempotency_key_replays(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    mock_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=1001)),
        edit_message_text=AsyncMock(),
    )
    monkeypatch.setattr(app.state, "bot", mock_bot, raising=False)

    target_date = (date.today() + timedelta(days=4)).strftime("%Y-%m-%d")
    payload = {
        "master_id": 0,
        "service_id": 2,
        "date": target_date,
        "start_time": "14:00",
        "client_name": "Алина Клиент",
        "client_phone": "+79991112233",
        "comment": "Без дизайна",
    }

    # 1. First request with Idempotency-Key creates booking #1
    res1 = await client.post(
        "/api/bookings",
        json=payload,
        headers={"X-Dev-User-Id": "999000101", "Idempotency-Key": "idem-key-001"},
    )
    assert res1.status_code == 200
    booking_id = res1.json()["booking_id"]
    first_send_calls = mock_bot.send_message.await_count

    # 2. Replay with same Idempotency-Key returns same booking_id without duplicate notifications
    res2 = await client.post(
        "/api/bookings",
        json=payload,
        headers={"X-Dev-User-Id": "999000101", "Idempotency-Key": "idem-key-001"},
    )
    assert res2.status_code == 200
    assert res2.json()["booking_id"] == booking_id
    assert mock_bot.send_message.await_count == first_send_calls

    # 3. Same Idempotency-Key with mismatched payload is rejected
    res_mismatch = await client.post(
        "/api/bookings",
        json={**payload, "start_time": "15:00"},
        headers={"X-Dev-User-Id": "999000101", "Idempotency-Key": "idem-key-001"},
    )
    assert res_mismatch.status_code == 409

    # 4. Second POST without Idempotency-Key for "any master" on same slot must NOT book master #2
    res_dup = await client.post(
        "/api/bookings",
        json=payload,
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_dup.status_code == 409
    assert "активная запись" in res_dup.json()["detail"].lower()

@pytest.mark.asyncio
async def test_strict_dto_validation_rejects_seconds_bad_phones_and_long_comments(client: AsyncClient):
    future_date = (date.today() + timedelta(days=5)).strftime("%Y-%m-%d")

    # Seconds component "10:30:99" must not slip through split(":")
    res_sec = await client.post(
        "/api/bookings",
        json={
            "master_id": 1,
            "service_id": 2,
            "date": future_date,
            "start_time": "10:30:99",
            "client_name": "Тест",
            "client_phone": "+79991112233",
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_sec.status_code == 422

    # Non-digit phone junk and >500 comment rejected
    res_phone = await client.post(
        "/api/bookings",
        json={
            "master_id": 1,
            "service_id": 2,
            "date": future_date,
            "start_time": "10:30",
            "client_name": "Тест",
            "client_phone": "notaphone",
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_phone.status_code == 422

    res_comment = await client.post(
        "/api/bookings",
        json={
            "master_id": 1,
            "service_id": 2,
            "date": future_date,
            "start_time": "10:30",
            "client_name": "Тест",
            "client_phone": "+79991112233",
            "comment": "x" * 501,
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_comment.status_code == 422

    # Admin manual-booking also rejects trailing seconds
    res_admin_sec = await client.post(
        "/api/admin/manual-booking",
        json={
            "master_id": 1,
            "service_id": 2,
            "date": future_date,
            "start_time": "10:30:99",
            "client_name": "Тест",
            "client_phone": "+79991112233",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_admin_sec.status_code == 422

    # Admin block rejects trailing seconds with 400
    res_block_sec = await client.post(
        "/api/admin/block",
        json={
            "master_id": 1,
            "date": future_date,
            "start_time": "10:30:99",
            "end_time": "12:00",
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_block_sec.status_code == 400

@pytest.mark.asyncio
async def test_db_interval_overlap_trigger_rejects_staggered_overlap(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=6)

    b1 = Booking(
        client_user_id=1,
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(14, 0),
        end_time=time(15, 30),
        price=2400.0,
        status="confirmed",
        client_name="Клиент A",
        client_phone="+79991112233",
    )
    db_session.add(b1)
    await db_session.commit()

    # Different start_time (15:00) overlapping 14:00-15:30 bypasses unique index, caught by DB trigger
    b_overlap = Booking(
        client_user_id=2,
        master_id=1,
        service_id=3,
        booking_date=target_date,
        start_time=time(15, 0),
        end_time=time(16, 0),
        price=1600.0,
        status="pending",
        client_name="Клиент B",
        client_phone="+79994445566",
    )
    db_session.add(b_overlap)
    with pytest.raises(IntegrityError, match="BOOKING_MASTER_INTERVAL_OVERLAP") as failure:
        await db_session.commit()
    assert failure.value.orig.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_TRIGGER
    assert is_active_slot_integrity_error(failure.value)
    await db_session.rollback()

    # Non-overlapping boundary 15:30-16:30 succeeds, but updating it back into 15:00-16:00 fails
    b_next = Booking(
        client_user_id=2,
        master_id=1,
        service_id=3,
        booking_date=target_date,
        start_time=time(15, 30),
        end_time=time(16, 30),
        price=1600.0,
        status="pending",
        client_name="Клиент C",
        client_phone="+79997778899",
    )
    db_session.add(b_next)
    await db_session.commit()

    b_next.start_time = time(15, 0)
    b_next.end_time = time(16, 0)
    with pytest.raises(IntegrityError, match="BOOKING_MASTER_INTERVAL_OVERLAP"):
        await db_session.commit()
    await db_session.rollback()

@pytest.mark.asyncio
async def test_transactional_outbox_persists_and_retries_failed_notifications(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])

    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000105,
            client_name="Ольга",
            client_phone="+79991234567",
            master_id=masters[0].id,
            service_id=2,
            booking_date=date.today() + timedelta(days=3),
            start_time=time(12, 0),
        )
    ).booking

    outbox = (
        await db_session.execute(
            select(NotificationOutbox).where(NotificationOutbox.booking_id == booking.id)
        )
    ).scalar_one()
    assert outbox.status == "pending"

    # Admin fails on first delivery attempt, master succeeds
    async def flaky_send(*args, **kwargs):
        chat_id = kwargs.get("chat_id") if "chat_id" in kwargs else args[0]
        if chat_id == 9001:
            raise RuntimeError("Telegram temporary timeout")
        return SimpleNamespace(message_id=777)

    flaky_bot = SimpleNamespace(send_message=AsyncMock(side_effect=flaky_send))
    await process_notification_outbox(db_session, flaky_bot)
    await db_session.refresh(outbox)
    assert outbox.status == "pending"
    assert outbox.attempts == 1
    assert outbox.next_attempt_at is not None

    # Make retry immediately eligible and recover Telegram availability
    outbox.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    healthy_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=888))
    )
    processed = await process_notification_outbox(db_session, healthy_bot)
    assert processed == 1
    await db_session.refresh(outbox)
    assert outbox.status == "sent"
    assert outbox.sent_at is not None

    retried_chat_ids = [
        c.kwargs.get("chat_id") if "chat_id" in c.kwargs else c.args[0]
        for c in healthy_bot.send_message.await_args_list
    ]
    assert 9001 in retried_chat_ids
    # Master card was already persisted in BookingMessage, so master is not spammed again
    assert 301 not in retried_chat_ids

@pytest.mark.asyncio
async def test_domain_exceptions_do_not_depend_on_message_text():
    from starlette.requests import Request

    req = Request({"type": "http", "method": "GET", "path": "/api/test", "headers": []})
    err_nf = await handle_lookup_error(req, EntityNotFoundError("Record vanished"))
    assert err_nf.status_code == 404

    err_text_only = await handle_value_error(req, ValueError("Элемент не найден в локальной строке"))
    assert err_text_only.status_code == 400

    assert isinstance(EntityNotFoundError("x"), LookupError)
    assert isinstance(BookingConflictError("x"), ValueError)

@pytest.mark.asyncio
async def test_healthcheck_verifies_database_and_reports_503_on_failure(client: AsyncClient):
    res_ok = await client.get("/api/health")
    assert res_ok.status_code == 200
    assert res_ok.json()["status"] == "ok"
    assert res_ok.json()["database"] == "ok"

    class BrokenSession:
        async def execute(self, *args, **kwargs):
            raise RuntimeError("SQLite unavailable")

    async def override_broken_db():
        yield BrokenSession()

    prev_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override_broken_db
    try:
        res_err = await client.get("/api/health")
        assert res_err.status_code == 503
        assert res_err.json()["status"] == "degraded"
        assert res_err.json()["database"] == "error"
    finally:
        if prev_override is not None:
            app.dependency_overrides[get_db] = prev_override
        else:
            app.dependency_overrides.pop(get_db, None)

@pytest.mark.asyncio
async def test_healthcheck_reports_503_in_prod_when_telegram_not_ready_while_live_is_200(
    client: AsyncClient, monkeypatch
):
    monkeypatch.setattr(settings, "dev_mode", False)
    monkeypatch.setattr(settings, "bot_token", "123456789:AAFakeTestToken")
    prev_ready = getattr(app.state, "telegram_ready", None)
    try:
        res_not_conf = await client.get("/api/health")
        assert res_not_conf.status_code == 503
        assert res_not_conf.json()["status"] == "degraded"
        assert res_not_conf.json()["telegram"] == "not_configured"

        res_live = await client.get("/api/live")
        assert res_live.status_code == 200
        assert res_live.json()["status"] == "ok"
        assert res_live.json()["database"] == "ok"

        monkeypatch.setattr(settings, "bot_token", "987654321:RealLookingBotTokenForTestOnly")
        app.state.telegram_ready = None
        res_starting = await client.get("/api/health")
        assert res_starting.status_code == 503
        assert res_starting.json()["status"] == "degraded"
        assert res_starting.json()["telegram"] == "starting"

        app.state.telegram_ready = False
        res_err = await client.get("/api/health")
        assert res_err.status_code == 503
        assert res_err.json()["telegram"] == "error"

        app.state.telegram_ready = True
        res_ready = await client.get("/api/health")
        assert res_ready.status_code == 200
        assert res_ready.json()["status"] == "ok"
        assert res_ready.json()["telegram"] == "ok"
    finally:
        app.state.telegram_ready = prev_ready

def test_alembic_upgrade_head_from_scratch_enforces_schema_and_triggers(tmp_path: Path):
    db_file = tmp_path / "migrated_from_scratch.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    _run_alembic_upgrade(db_url)

    conn = sqlite3.connect(str(db_file))
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"users", "masters", "services", "bookings", "idempotency_records", "notification_outbox"}.issubset(
            tables
        )
        triggers = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        }
        assert {"trg_bookings_no_overlap_insert", "trg_bookings_no_overlap_update"}.issubset(triggers)

        # Seed minimal FK rows and verify DB trigger rejects overlapping booking in migrated DB
        target_day = (date.today() + timedelta(days=10)).isoformat()
        conn.execute("INSERT INTO users(telegram_id, full_name, role, is_active, created_at) VALUES(1, 'U', 'client', 1, datetime('now'))")
        conn.execute("INSERT INTO masters(full_name, specialization, experience_years, is_active) VALUES('M', 'S', 2, 1)")
        conn.execute("INSERT INTO services(category, name, duration_minutes, price, is_active) VALUES('C', 'S', 60, 1000, 1)")
        conn.execute(
            "INSERT INTO bookings(client_user_id, master_id, service_id, booking_date, start_time, end_time, price, status, is_any_master, client_name, client_phone, created_at) "
            "VALUES(1, 1, 1, ?, '14:00:00.000000', '15:30:00.000000', 1000, 'confirmed', 0, 'A', '+79991112233', datetime('now'))",
            (target_day,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="BOOKING_MASTER_INTERVAL_OVERLAP"):
            conn.execute(
                "INSERT INTO bookings(client_user_id, master_id, service_id, booking_date, start_time, end_time, price, status, is_any_master, client_name, client_phone, created_at) "
                "VALUES(1, 1, 1, ?, '15:00:00.000000', '16:00:00.000000', 1000, 'pending', 0, 'B', '+79991112233', datetime('now'))",
                (target_day,),
            )
    finally:
        conn.close()

@pytest.mark.asyncio
async def test_admin_routes_return_404_for_missing_entities(client: AsyncClient):
    headers = {"X-Dev-User-Id": "5568814893"}
    target_day = (date.today() + timedelta(days=5)).isoformat()

    assert (await client.post("/api/admin/bookings/999999/confirm", headers=headers)).status_code == 404
    assert (await client.post("/api/admin/bookings/999999/cancel", headers=headers)).status_code == 404
    assert (await client.post("/api/admin/bookings/999999/complete", headers=headers)).status_code == 404
    assert (await client.delete("/api/admin/block/999999", headers=headers)).status_code == 404
    res_blk = await client.post(
        "/api/admin/block",
        json={
            "master_id": 999999,
            "date": target_day,
            "start_time": "13:00",
            "end_time": "14:00",
            "reason": "Обед",
        },
        headers=headers,
    )
    assert res_blk.status_code == 404

@pytest.mark.asyncio
async def test_any_master_past_date_returns_400_not_409(client: AsyncClient):
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    res = await client.post(
        "/api/bookings",
        json={
            "master_id": 0,
            "service_id": 1,
            "date": yesterday,
            "start_time": "12:00",
            "client_name": "Прошлое Время",
            "client_phone": "+79991112233",
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res.status_code == 400

@pytest.mark.asyncio
async def test_idempotency_key_recovers_when_booking_deleted_set_null(
    client: AsyncClient,
    db_session: AsyncSession,
):
    from core.models import IdempotencyRecord

    target_day = (date.today() + timedelta(days=6)).isoformat()
    payload = {
        "master_id": 1,
        "service_id": 2,
        "date": target_day,
        "start_time": "11:00",
        "client_name": "Идемпотентный Клиент",
        "client_phone": "+79991112233",
    }
    headers = {"X-Dev-User-Id": "999000101", "Idempotency-Key": "idem-set-null-1"}

    res1 = await client.post("/api/bookings", json=payload, headers=headers)
    assert res1.status_code == 200
    first_id = res1.json()["booking_id"]

    # Simulate booking cleanup leaving IdempotencyRecord.booking_id = NULL
    booking_row = await db_session.get(Booking, first_id)
    assert booking_row is not None
    await db_session.delete(booking_row)
    await db_session.commit()

    idem_row = (
        await db_session.execute(
            select(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == "idem-set-null-1")
        )
    ).scalar_one()
    idem_row.booking_id = None
    await db_session.commit()

    res2 = await client.post("/api/bookings", json=payload, headers=headers)
    assert res2.status_code == 200
    recreated_id = res2.json()["booking_id"]
    await db_session.refresh(idem_row)
    assert idem_row.booking_id == recreated_id

@pytest.mark.asyncio
async def test_catalog_rejects_zero_admin_id_archived_service_and_non_finite_price(db_session: AsyncSession):
    from core.catalog_service import create_service, delete_service, toggle_service_active, update_service_price
    from core.models import to_money

    with pytest.raises(PermissionError):
        await create_service(db_session, "Категория", "Услуга", admin_telegram_id=0)

    with pytest.raises(ValueError):
        to_money(float("inf"))

    await delete_service(db_session, 2, admin_telegram_id=5568814893)
    with pytest.raises(EntityNotFoundError):
        await toggle_service_active(db_session, 2, admin_telegram_id=5568814893)
    with pytest.raises(EntityNotFoundError):
        await update_service_price(db_session, 2, 1500.0, admin_telegram_id=5568814893)

@pytest.mark.asyncio
async def test_salon_settings_validation_and_slot_horizon(client: AsyncClient, db_session: AsyncSession):
    from core.slot_service import get_available_slots

    headers = {"X-Dev-User-Id": "5568814893"}
    assert (await client.put("/api/admin/salon", json={"timeout_today_minutes": 0}, headers=headers)).status_code == 422
    assert (await client.put("/api/admin/salon", json={"timeout_future_minutes": 10**9}, headers=headers)).status_code == 422
    assert (await client.put("/api/admin/salon", json={"name": "   "}, headers=headers)).status_code == 422

    beyond_horizon = date.today() + timedelta(days=365)
    assert await get_available_slots(db_session, 1, 1, beyond_horizon) == []

def test_cross_table_interval_triggers_enforce_and_downgrade_cleanly(tmp_path: Path):
    from alembic.config import Config

    from alembic import command

    db_file = tmp_path / "cross_triggers.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    _run_alembic_upgrade(db_url)

    conn = sqlite3.connect(str(db_file))
    try:
        triggers = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        }
        assert {
            "trg_bookings_no_blocked_overlap_insert",
            "trg_bookings_no_blocked_overlap_update",
            "trg_blocked_no_booking_overlap_insert",
            "trg_blocked_no_booking_overlap_update",
        }.issubset(triggers)

        target_day = (date.today() + timedelta(days=12)).isoformat()
        other_day = (date.today() + timedelta(days=13)).isoformat()
        conn.execute("INSERT INTO users(telegram_id, full_name, role, is_active, created_at) VALUES(1, 'U', 'client', 1, datetime('now'))")
        conn.execute("INSERT INTO masters(full_name, specialization, experience_years, is_active) VALUES('M', 'S', 2, 1)")
        conn.execute("INSERT INTO services(category, name, duration_minutes, price, is_active) VALUES('C', 'S', 60, 1000, 1)")

        # 1. Blocked interval prevents overlapping active booking insert & update, but allows cancelled insert
        conn.execute(
            "INSERT INTO blocked_intervals(master_id, booking_date, start_time, end_time, reason) "
            "VALUES(1, ?, '12:00:00.000000', '13:00:00.000000', 'Обед')",
            (target_day,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="BOOKING_BLOCKED_INTERVAL_OVERLAP"):
            conn.execute(
                "INSERT INTO bookings(client_user_id, master_id, service_id, booking_date, start_time, end_time, price, status, is_any_master, client_name, client_phone, created_at) "
                "VALUES(1, 1, 1, ?, '12:30:00.000000', '13:30:00.000000', 1000, 'pending', 0, 'A', '+79991112233', datetime('now'))",
                (target_day,),
            )

        conn.execute(
            "INSERT INTO bookings(client_user_id, master_id, service_id, booking_date, start_time, end_time, price, status, is_any_master, client_name, client_phone, created_at) "
            "VALUES(1, 1, 1, ?, '12:30:00.000000', '13:30:00.000000', 1000, 'cancelled_by_client', 0, 'Cancelled', '+79991112233', datetime('now'))",
            (target_day,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="BOOKING_BLOCKED_INTERVAL_OVERLAP"):
            conn.execute(
                "UPDATE bookings SET status = 'confirmed' WHERE client_name = 'Cancelled'"
            )

        # 2. Active booking prevents overlapping blocked interval insert & update, cancelled booking does not
        conn.execute(
            "INSERT INTO bookings(client_user_id, master_id, service_id, booking_date, start_time, end_time, price, status, is_any_master, client_name, client_phone, created_at) "
            "VALUES(1, 1, 1, ?, '15:00:00.000000', '16:00:00.000000', 1000, 'confirmed', 0, 'Active', '+79991112233', datetime('now'))",
            (target_day,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="BLOCKED_INTERVAL_BOOKING_OVERLAP"):
            conn.execute(
                "INSERT INTO blocked_intervals(master_id, booking_date, start_time, end_time, reason) "
                "VALUES(1, ?, '15:30:00.000000', '16:30:00.000000', 'Конфликт')",
                (target_day,),
            )

        conn.execute(
            "INSERT INTO blocked_intervals(master_id, booking_date, start_time, end_time, reason) "
            "VALUES(1, ?, '17:00:00.000000', '18:00:00.000000', 'Свободно')",
            (other_day,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="BLOCKED_INTERVAL_BOOKING_OVERLAP"):
            conn.execute(
                "UPDATE blocked_intervals SET booking_date = ?, start_time = '14:30:00.000000', end_time = '15:30:00.000000' WHERE reason = 'Свободно'",
                (target_day,),
            )
    finally:
        conn.close()

    # 3. Verify clean Alembic downgrade and re-upgrade
    root_dir = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(root_dir / "alembic.ini"))
    alembic_cfg.attributes["database_url"] = db_url
    command.downgrade(alembic_cfg, "9f3a8b21c4d0")

    conn = sqlite3.connect(str(db_file))
    try:
        triggers_after_downgrade = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        }
        assert "trg_bookings_no_blocked_overlap_insert" not in triggers_after_downgrade
        assert "trg_blocked_no_booking_overlap_insert" not in triggers_after_downgrade
    finally:
        conn.close()

    command.upgrade(alembic_cfg, "head")
    conn = sqlite3.connect(str(db_file))
    try:
        triggers_after_reupgrade = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        }
        assert {
            "trg_bookings_no_blocked_overlap_insert",
            "trg_bookings_no_blocked_overlap_update",
            "trg_blocked_no_booking_overlap_insert",
            "trg_blocked_no_booking_overlap_update",
        }.issubset(triggers_after_reupgrade)
    finally:
        conn.close()

@pytest.mark.asyncio
async def test_admin_routes_return_404_for_missing_entities(client: AsyncClient):
    headers = {"X-Dev-User-Id": "5568814893"}
    target_day = (date.today() + timedelta(days=5)).isoformat()

    assert (await client.post("/api/admin/bookings/999999/confirm", headers=headers)).status_code == 404
    assert (await client.post("/api/admin/bookings/999999/cancel", headers=headers)).status_code == 404
    assert (await client.post("/api/admin/bookings/999999/complete", headers=headers)).status_code == 404
    assert (await client.delete("/api/admin/block/999999", headers=headers)).status_code == 404
    res_blk = await client.post(
        "/api/admin/block",
        json={
            "master_id": 999999,
            "date": target_day,
            "start_time": "13:00",
            "end_time": "14:00",
            "reason": "Обед",
        },
        headers=headers,
    )
    assert res_blk.status_code == 404

@pytest.mark.asyncio
async def test_any_master_past_date_returns_400_not_409(client: AsyncClient):
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    res = await client.post(
        "/api/bookings",
        json={
            "master_id": 0,
            "service_id": 1,
            "date": yesterday,
            "start_time": "12:00",
            "client_name": "Прошлое Время",
            "client_phone": "+79991112233",
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res.status_code == 400

@pytest.mark.asyncio
async def test_idempotency_key_recovers_when_booking_deleted_set_null(
    client: AsyncClient,
    db_session: AsyncSession,
):
    from core.models import IdempotencyRecord

    target_day = (date.today() + timedelta(days=6)).isoformat()
    payload = {
        "master_id": 1,
        "service_id": 2,
        "date": target_day,
        "start_time": "11:00",
        "client_name": "Идемпотентный Клиент",
        "client_phone": "+79991112233",
    }
    headers = {"X-Dev-User-Id": "999000101", "Idempotency-Key": "idem-set-null-1"}

    res1 = await client.post("/api/bookings", json=payload, headers=headers)
    assert res1.status_code == 200
    first_id = res1.json()["booking_id"]

    # Simulate booking cleanup leaving IdempotencyRecord.booking_id = NULL
    booking_row = await db_session.get(Booking, first_id)
    assert booking_row is not None
    await db_session.delete(booking_row)
    await db_session.commit()

    idem_row = (
        await db_session.execute(
            select(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == "idem-set-null-1")
        )
    ).scalar_one()
    idem_row.booking_id = None
    await db_session.commit()

    res2 = await client.post("/api/bookings", json=payload, headers=headers)
    assert res2.status_code == 200
    recreated_id = res2.json()["booking_id"]
    await db_session.refresh(idem_row)
    assert idem_row.booking_id == recreated_id

@pytest.mark.asyncio
async def test_catalog_rejects_zero_admin_id_archived_service_and_non_finite_price(db_session: AsyncSession):
    from core.catalog_service import create_service, delete_service, toggle_service_active, update_service_price
    from core.models import to_money

    with pytest.raises(PermissionError):
        await create_service(db_session, "Категория", "Услуга", admin_telegram_id=0)

    with pytest.raises(ValueError):
        to_money(float("inf"))

    await delete_service(db_session, 2, admin_telegram_id=5568814893)
    with pytest.raises(EntityNotFoundError):
        await toggle_service_active(db_session, 2, admin_telegram_id=5568814893)
    with pytest.raises(EntityNotFoundError):
        await update_service_price(db_session, 2, 1500.0, admin_telegram_id=5568814893)

@pytest.mark.asyncio
async def test_salon_settings_validation_and_slot_horizon(client: AsyncClient, db_session: AsyncSession):
    from core.slot_service import get_available_slots

    headers = {"X-Dev-User-Id": "5568814893"}
    assert (await client.put("/api/admin/salon", json={"timeout_today_minutes": 0}, headers=headers)).status_code == 422
    assert (await client.put("/api/admin/salon", json={"timeout_future_minutes": 10**9}, headers=headers)).status_code == 422
    assert (await client.put("/api/admin/salon", json={"name": "   "}, headers=headers)).status_code == 422

    beyond_horizon = date.today() + timedelta(days=365)
    assert await get_available_slots(db_session, 1, 1, beyond_horizon) == []

def test_cross_table_interval_triggers_enforce_and_downgrade_cleanly(tmp_path: Path):
    from alembic.config import Config

    from alembic import command

    db_file = tmp_path / "cross_triggers.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    _run_alembic_upgrade(db_url)

    conn = sqlite3.connect(str(db_file))
    try:
        triggers = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        }
        assert {
            "trg_bookings_no_blocked_overlap_insert",
            "trg_bookings_no_blocked_overlap_update",
            "trg_blocked_no_booking_overlap_insert",
            "trg_blocked_no_booking_overlap_update",
        }.issubset(triggers)

        target_day = (date.today() + timedelta(days=12)).isoformat()
        other_day = (date.today() + timedelta(days=13)).isoformat()
        conn.execute("INSERT INTO users(telegram_id, full_name, role, is_active, created_at) VALUES(1, 'U', 'client', 1, datetime('now'))")
        conn.execute("INSERT INTO masters(full_name, specialization, experience_years, is_active) VALUES('M', 'S', 2, 1)")
        conn.execute("INSERT INTO services(category, name, duration_minutes, price, is_active) VALUES('C', 'S', 60, 1000, 1)")

        # 1. Blocked interval prevents overlapping active booking insert & update, but allows cancelled insert
        conn.execute(
            "INSERT INTO blocked_intervals(master_id, booking_date, start_time, end_time, reason) "
            "VALUES(1, ?, '12:00:00.000000', '13:00:00.000000', 'Обед')",
            (target_day,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="BOOKING_BLOCKED_INTERVAL_OVERLAP"):
            conn.execute(
                "INSERT INTO bookings(client_user_id, master_id, service_id, booking_date, start_time, end_time, price, status, is_any_master, client_name, client_phone, created_at) "
                "VALUES(1, 1, 1, ?, '12:30:00.000000', '13:30:00.000000', 1000, 'pending', 0, 'A', '+79991112233', datetime('now'))",
                (target_day,),
            )

        conn.execute(
            "INSERT INTO bookings(client_user_id, master_id, service_id, booking_date, start_time, end_time, price, status, is_any_master, client_name, client_phone, created_at) "
            "VALUES(1, 1, 1, ?, '12:30:00.000000', '13:30:00.000000', 1000, 'cancelled_by_client', 0, 'Cancelled', '+79991112233', datetime('now'))",
            (target_day,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="BOOKING_BLOCKED_INTERVAL_OVERLAP"):
            conn.execute(
                "UPDATE bookings SET status = 'confirmed' WHERE client_name = 'Cancelled'"
            )

        # 2. Active booking prevents overlapping blocked interval insert & update, cancelled booking does not
        conn.execute(
            "INSERT INTO bookings(client_user_id, master_id, service_id, booking_date, start_time, end_time, price, status, is_any_master, client_name, client_phone, created_at) "
            "VALUES(1, 1, 1, ?, '15:00:00.000000', '16:00:00.000000', 1000, 'confirmed', 0, 'Active', '+79991112233', datetime('now'))",
            (target_day,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="BLOCKED_INTERVAL_BOOKING_OVERLAP"):
            conn.execute(
                "INSERT INTO blocked_intervals(master_id, booking_date, start_time, end_time, reason) "
                "VALUES(1, ?, '15:30:00.000000', '16:30:00.000000', 'Конфликт')",
                (target_day,),
            )

        conn.execute(
            "INSERT INTO blocked_intervals(master_id, booking_date, start_time, end_time, reason) "
            "VALUES(1, ?, '17:00:00.000000', '18:00:00.000000', 'Свободно')",
            (other_day,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="BLOCKED_INTERVAL_BOOKING_OVERLAP"):
            conn.execute(
                "UPDATE blocked_intervals SET booking_date = ?, start_time = '14:30:00.000000', end_time = '15:30:00.000000' WHERE reason = 'Свободно'",
                (target_day,),
            )
    finally:
        conn.close()

    # 3. Verify clean Alembic downgrade and re-upgrade
    root_dir = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(root_dir / "alembic.ini"))
    alembic_cfg.attributes["database_url"] = db_url
    command.downgrade(alembic_cfg, "9f3a8b21c4d0")

    conn = sqlite3.connect(str(db_file))
    try:
        triggers_after_downgrade = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        }
        assert "trg_bookings_no_blocked_overlap_insert" not in triggers_after_downgrade
        assert "trg_blocked_no_booking_overlap_insert" not in triggers_after_downgrade
    finally:
        conn.close()

    command.upgrade(alembic_cfg, "head")
    conn = sqlite3.connect(str(db_file))
    try:
        triggers_after_reupgrade = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        }
        assert {
            "trg_bookings_no_blocked_overlap_insert",
            "trg_bookings_no_blocked_overlap_update",
            "trg_blocked_no_booking_overlap_insert",
            "trg_blocked_no_booking_overlap_update",
        }.issubset(triggers_after_reupgrade)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_find_idempotent_replay_rejects_empty_hash_mismatch(db_session):
    from core.booking_guards import find_idempotent_replay
    from core.exceptions import BookingConflictError
    from core.models import IdempotencyRecord

    record = IdempotencyRecord(
        scope="create_booking",
        actor_telegram_id=999000777,
        idempotency_key="idem-empty-hash",
        request_hash="abc123def456",
        booking_id=None,
        response_json="{}",
    )
    db_session.add(record)
    await db_session.commit()

    for bad_hash in ("", None):
        with pytest.raises(BookingConflictError, match="идемпотентности"):
            await find_idempotent_replay(db_session, 999000777, "idem-empty-hash", bad_hash)


@pytest.mark.asyncio
async def test_resolve_manual_client_telegram_id_matches_formatted_phone_via_sql(db_session):
    from core.booking_queries import resolve_manual_client_telegram_id
    from core.models import User

    existing = User(
        telegram_id=-123456789,
        full_name="Форматированный Клиент",
        phone="8 (999) 111-22-33",
        role="client",
        is_active=True,
    )
    db_session.add(existing)
    await db_session.commit()

    resolved = await resolve_manual_client_telegram_id(db_session, "+79991112233")
    assert resolved == -123456789


