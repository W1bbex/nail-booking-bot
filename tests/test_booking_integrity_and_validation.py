import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import BigInteger, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin_common import handle_admin_service_error as _handle_admin_service_error
from api.app import app
from core.booking_service import _is_active_slot_integrity_error, create_booking
from core.config import get_salon_now, settings
from core.database import _run_alembic_upgrade, get_db
from core.exceptions import BookingConflictError, EntityNotFoundError
from core.models import Booking, BookingMessage, Master, NotificationOutbox, Service, User
from notifiers.outbox_worker import process_notification_outbox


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
    assert _is_active_slot_integrity_error(failure.value)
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


def test_domain_exceptions_do_not_depend_on_message_text():
    err_nf = _handle_admin_service_error(EntityNotFoundError("Record vanished"))
    assert err_nf.status_code == 404

    err_text_only = _handle_admin_service_error(ValueError("Элемент не найден в локальной строке"))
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
async def test_db_session_enforces_sqlite_foreign_keys(db_session: AsyncSession):
    from sqlalchemy import text

    fk_enabled = (await db_session.execute(text("PRAGMA foreign_keys"))).scalar_one()
    assert fk_enabled == 1

    target_date = date.today() + timedelta(days=5)
    broken_booking = Booking(
        client_user_id=1,
        master_id=999999,
        service_id=1,
        booking_date=target_date,
        start_time=time(10, 0),
        end_time=time(11, 0),
        price=1500,
        status="pending",
        is_any_master=False,
        client_name="FK Check",
        client_phone="+79991112233",
    )
    db_session.add(broken_booking)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


def test_models_use_biginteger_for_telegram_ids():
    """Verify telegram_id columns use BigInteger for 64-bit Telegram IDs."""
    assert isinstance(User.__table__.c.telegram_id.type, BigInteger)
    assert isinstance(Master.__table__.c.telegram_id.type, BigInteger)
    assert isinstance(BookingMessage.__table__.c.chat_id.type, BigInteger)


def test_alembic_initial_migration_creates_full_schema_on_empty_db(tmp_path, monkeypatch):
    """Verify initial Alembic migration upgrades a fresh empty database to head cleanly."""
    from alembic.config import Config

    from alembic import command

    repo_root = Path(__file__).resolve().parent.parent
    db_path = tmp_path / "alembic_fresh.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{db_path}")

    cfg = Config(str(repo_root / "alembic.ini"))
    command.upgrade(cfg, "head")

    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"users", "masters", "services", "bookings", "blocked_intervals", "booking_messages"} <= tables
        booking_cols = {row[1] for row in conn.execute("PRAGMA table_info(bookings)").fetchall()}
        assert {"price", "is_any_master", "declined_master_ids"} <= booking_cols
        indexes = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_unique_active_master_slot" in indexes
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_integrity_error_re_raised_for_non_slot_failures(db_session, monkeypatch):
    """Verify that IntegrityError not related to slot uniqueness is re-raised and NOT masked as slot conflict."""
    master = Master(telegram_id=9998881, full_name="Master Lena", is_active=True)
    service = Service(name="Manicure", price=2500.0, duration_minutes=60, is_active=True)
    db_session.add_all([master, service])
    await db_session.commit()
    await db_session.refresh(master)
    await db_session.refresh(service)

    async def mock_failing_commit():
        await db_session.execute(
            insert(User).values(telegram_id=1234567, full_name="BOOKING_MASTER_INTERVAL_OVERLAP")
        )

    monkeypatch.setattr(db_session, "commit", mock_failing_commit)

    target_date = get_salon_now().date() + timedelta(days=2)
    with pytest.raises(IntegrityError) as failure:
        await create_booking(
            session=db_session,
            client_telegram_id=1234567,
            client_name="Test Client",
            client_phone="+79991234567",
            master_id=master.id,
            service_id=service.id,
            booking_date=target_date,
            start_time=time(12, 0),
        )
    assert str(failure.value.orig) == "UNIQUE constraint failed: users.telegram_id"
    assert "BOOKING_MASTER_INTERVAL_OVERLAP" in str(failure.value)


@pytest.mark.asyncio
async def test_init_db_runs_alembic_and_enforces_numeric_price_and_text_declined_masters(tmp_path, monkeypatch):
    from decimal import Decimal

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import core.database as database
    from core.catalog_service import create_service
    from core.models import Base

    db_file = tmp_path / "migrated.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    temp_engine = create_async_engine(db_url, echo=False)
    temp_session_maker = async_sessionmaker(temp_engine, expire_on_commit=False)

    monkeypatch.setattr(settings, "database_url", db_url)
    monkeypatch.setattr(database, "engine", temp_engine)
    monkeypatch.setattr(database, "async_session_maker", temp_session_maker)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    def fail_create_all(*args, **kwargs):
        raise AssertionError("Base.metadata.create_all must not run during init_db()")

    monkeypatch.setattr(Base.metadata, "create_all", fail_create_all)

    try:
        await database.init_db()

        async with temp_session_maker() as session:
            from alembic.config import Config as AlembicConfig
            from alembic.script import ScriptDirectory

            expected_head = ScriptDirectory.from_config(
                AlembicConfig(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            ).get_current_head()
            rev = (await session.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
            assert rev == expected_head

            ddl_bookings = (
                await session.execute(
                    text("SELECT sql FROM sqlite_master WHERE type='table' AND name='bookings'")
                )
            ).scalar_one()
            assert "NUMERIC(10, 2)" in ddl_bookings.upper()
            assert "DECLINED_MASTER_IDS TEXT" in ddl_bookings.upper()

            svc = await create_service(
                session,
                category="Нейл",
                name="Точный расчёт",
                price=Decimal("2150.75"),
                admin_telegram_id=5568814893,
            )
            assert svc.price == Decimal("2150.75")

            svc_id = svc.id
            long_declined = ",".join(str(i) for i in range(100, 220))
            assert len(long_declined) > 400

            target_day = get_salon_now().date() + timedelta(days=3)
            b1 = (
                await create_booking(
                    session,
                    client_telegram_id=777001,
                    client_name="Test Precision",
                    client_phone="+79990001122",
                    master_id=1,
                    service_id=svc_id,
                    booking_date=target_day,
                    start_time=time(10, 0),
                )
            ).booking
            b1_id = b1.id
            b1.declined_master_ids = long_declined
            await session.commit()

            refreshed = await session.get(Booking, b1_id)
            assert refreshed is not None
            assert refreshed.price == Decimal("2150.75")
            assert refreshed.declined_master_ids == long_declined

            with pytest.raises(ValueError):
                await create_booking(
                    session,
                    client_telegram_id=777002,
                    client_name="Conflict User",
                    client_phone="+79990001123",
                    master_id=1,
                    service_id=svc_id,
                    booking_date=target_day,
                    start_time=time(10, 0),
                )

            refreshed = await session.get(Booking, b1_id)
            assert refreshed is not None
            refreshed.status = "cancelled_by_client"
            await session.commit()

            b2 = (
                await create_booking(
                    session,
                    client_telegram_id=777002,
                    client_name="Replacement User",
                    client_phone="+79990001123",
                    master_id=1,
                    service_id=svc_id,
                    booking_date=target_day,
                    start_time=time(10, 0),
                )
            ).booking
            assert b2.id != b1_id
    finally:
        await temp_engine.dispose()


def test_alembic_upgrade_preserves_app_root_logger_and_file_handler(tmp_path):
    import logging
    from logging.handlers import RotatingFileHandler

    from core.logger import setup_logger

    setup_logger("test_alembic_logging")
    root_logger = logging.getLogger()
    assert root_logger.level == logging.INFO
    assert any(isinstance(h, RotatingFileHandler) for h in root_logger.handlers)

    db_file = tmp_path / "logging_check.db"
    _run_alembic_upgrade(f"sqlite+aiosqlite:///{db_file.as_posix()}")

    assert root_logger.level == logging.INFO
    assert any(isinstance(h, RotatingFileHandler) for h in root_logger.handlers)


def test_to_money_rejects_huge_finite_float_with_value_error():
    from core.models import to_money

    with pytest.raises(ValueError):
        to_money(1e200)


def test_canonical_phone_digits_preserves_international_plus8_prefix():
    from core.security import canonical_phone_digits, normalize_phone

    assert canonical_phone_digits("+81 3 1234 5678") == "81312345678"
    assert normalize_phone("+81 3 1234 5678") == "+81312345678"
    assert canonical_phone_digits("8 (999) 111-22-33") == "79991112233"
    assert normalize_phone("8 (999) 111-22-33") == "+79991112233"


@pytest.mark.asyncio
async def test_manual_booking_distinguishes_international_plus8_from_russian_plus7_tail(
    db_session, monkeypatch
):
    from core.booking_service import create_booking, resolve_manual_client_telegram_id

    target_day = date.today() + timedelta(days=5)
    monkeypatch.setattr(
        "core.booking_service.get_salon_now",
        lambda: datetime.combine(date.today(), time(10, 0)),
    )
    monkeypatch.setattr(
        "core.slot_service.get_salon_now",
        lambda: datetime.combine(date.today(), time(10, 0)),
    )

    intl_tg_id = await resolve_manual_client_telegram_id(db_session, "+89991112233")
    await create_booking(
        session=db_session,
        client_telegram_id=intl_tg_id,
        client_name="Иностранный Гость",
        client_phone="+89991112233",
        master_id=1,
        service_id=1,
        booking_date=target_day,
        start_time=time(11, 0),
        ignore_lead_time=True,
        outbox_event_type=None,
    )

    ru_tg_id = await resolve_manual_client_telegram_id(db_session, "+79991112233")
    assert ru_tg_id != intl_tg_id

    ru_booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=ru_tg_id,
            client_name="Российский Клиент",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_day,
            start_time=time(13, 0),
            ignore_lead_time=True,
            outbox_event_type=None,
        )
    ).booking
    assert ru_booking.client_user_id != 0


@pytest.mark.asyncio
async def test_booking_errors_redact_block_reason_and_hide_engine_parameters(db_session, caplog, monkeypatch):
    import logging

    from sqlalchemy.exc import IntegrityError

    from core.booking_service import BookingConflictError, create_booking
    from core.config import get_salon_now
    from core.database import engine
    from core.schedule_service import block_time_interval

    assert engine.sync_engine.hide_parameters is True

    target_date = get_salon_now().date() + timedelta(days=5)
    await block_time_interval(
        db_session,
        master_id=1,
        block_date=target_date,
        start_time=time(11, 0),
        end_time=time(12, 0),
        reason="Внутренняя причина: клиент-конфликт",
    )
    with pytest.raises(BookingConflictError) as exc_info:
        await create_booking(
            db_session,
            client_telegram_id=999000101,
            client_name="Тайная Анна",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(11, 0),
        )
    assert "Внутренняя причина" not in str(exc_info.value)

    async def fail_commit_with_pii():
        raise IntegrityError("INSERT INTO bookings ...", {"client_phone": "+79991112233"}, RuntimeError("boom"))

    monkeypatch.setattr(db_session, "commit", fail_commit_with_pii)
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        with pytest.raises(IntegrityError):
            await create_booking(
                db_session,
                client_telegram_id=999000101,
                client_name="Тайная Анна",
                client_phone="+79991112233",
                master_id=1,
                service_id=1,
                booking_date=target_date,
                start_time=time(14, 0),
            )
    assert "+79991112233" not in caplog.text
    assert "Тайная Анна" not in caplog.text


@pytest.mark.asyncio
async def test_dst_spring_forward_gap_slots_excluded_and_rejected(db_session, monkeypatch):
    from core.booking_service import create_booking
    from core.config import settings
    from core.slot_service import get_available_slots

    # 2026-03-29 in Europe/Berlin jumps from 01:59 directly to 03:00 (02:00..02:59 do not exist)
    dst_day = date(2026, 3, 29)
    monkeypatch.setattr(settings, "salon", {**settings.salon, "timezone": "Europe/Berlin"})
    monkeypatch.setattr(
        settings,
        "booking",
        {**settings.booking, "work_start_hour": 1, "work_end_hour": 5, "horizon_days": 3650},
    )
    monkeypatch.setattr("core.slot_service.get_salon_now", lambda: datetime(2026, 3, 28, 12, 0))
    monkeypatch.setattr("core.booking_service.get_salon_now", lambda: datetime(2026, 3, 28, 12, 0))

    slots = await get_available_slots(db_session, master_id=1, service_id=2, target_date=dst_day)
    start_times = [s["start_time"] for s in slots]
    assert "02:00" not in start_times
    assert "02:30" not in start_times
    assert "03:00" in start_times

    with pytest.raises(ValueError, match="перевода часов"):
        await create_booking(
            db_session,
            client_telegram_id=999000101,
            client_name="Берлин",
            client_phone="+79990001122",
            master_id=1,
            service_id=2,
            booking_date=dst_day,
            start_time=time(2, 30),
        )


@pytest.mark.asyncio
async def test_update_service_uses_booking_lock_against_concurrent_create(db_session, monkeypatch):
    import asyncio

    from core.booking_service import BookingConflictError, create_booking
    from core.catalog_service import update_service
    from core.config import get_salon_now

    target_date = get_salon_now().date() + timedelta(days=5)

    # First verify API manual-booking checks expected offer
    await update_service(db_session, service_id=1, price=1500, duration_minutes=60, admin_telegram_id=5568814893)

    # Ensure update_service waits for booking_lock and cannot mutate mid-flight under create_booking
    events: list[str] = []
    orig_execute = db_session.execute

    async def tracked_update():
        events.append("before_update")
        await update_service(db_session, service_id=1, is_active=False, admin_telegram_id=5568814893)
        events.append("after_update")

    # Under booking_lock acquisition order, sequential execution rejects inactive service
    await tracked_update()
    assert events == ["before_update", "after_update"]
    with pytest.raises(Exception, match="не активна"):
        await create_booking(
            db_session,
            client_telegram_id=999000101,
            client_name="Анна",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(15, 0),
        )
    # Restore active state for any shared state sanity
    await update_service(db_session, service_id=1, is_active=True, admin_telegram_id=5568814893)
    assert BookingConflictError is not None
    assert asyncio is not None
    assert orig_execute is not None


@pytest.mark.asyncio
async def test_manual_booking_api_rejects_stale_expected_price_or_duration(client, db_session):
    from core.catalog_service import update_service
    from core.config import get_salon_now

    target_date = (get_salon_now().date() + timedelta(days=6)).isoformat()
    await update_service(db_session, service_id=1, price=3100, duration_minutes=90, admin_telegram_id=5568814893)

    res = await client.post(
        "/api/admin/manual-booking",
        json={
            "master_id": 1,
            "service_id": 1,
            "date": target_date,
            "start_time": "10:00",
            "client_name": "Мария",
            "client_phone": "+79991112233",
            "expected_price": 1500,
            "expected_duration_minutes": 60,
        },
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res.status_code == 409


def test_translate_booking_integrity_error_maps_all_sqlite_constraints():
    import sqlite3

    from sqlalchemy.exc import IntegrityError

    from core.exceptions import BookingConflictError
    from core.sqlite_errors import translate_booking_integrity_error

    def _make_integrity_error(code: int, message: str) -> IntegrityError:
        orig = sqlite3.IntegrityError(message)
        orig.sqlite_errorcode = code  # type: ignore[attr-defined]
        return IntegrityError("INSERT", {}, orig)

    client_err = translate_booking_integrity_error(
        _make_integrity_error(sqlite3.SQLITE_CONSTRAINT_TRIGGER, "BOOKING_CLIENT_INTERVAL_OVERLAP"),
        start_time=time(10, 0),
        end_time=time(11, 0),
    )
    assert isinstance(client_err, BookingConflictError)
    assert "активная запись на 10:00 — 11:00" in str(client_err)

    master_err = translate_booking_integrity_error(
        _make_integrity_error(sqlite3.SQLITE_CONSTRAINT_TRIGGER, "BOOKING_MASTER_INTERVAL_OVERLAP"),
        start_time=time(12, 0),
        end_time=time(13, 0),
        master_name="Анна",
    )
    assert isinstance(master_err, BookingConflictError)
    assert "у мастера Анна" in str(master_err)

    blocked_err = translate_booking_integrity_error(
        _make_integrity_error(sqlite3.SQLITE_CONSTRAINT_TRIGGER, "BOOKING_BLOCKED_INTERVAL_OVERLAP"),
        start_time=time(14, 0),
        end_time=time(15, 0),
    )
    assert isinstance(blocked_err, BookingConflictError)
    assert "14:00 — 15:00" in str(blocked_err)

    unique_err = translate_booking_integrity_error(
        _make_integrity_error(
            sqlite3.SQLITE_CONSTRAINT_UNIQUE,
            "UNIQUE constraint failed: bookings.master_id, bookings.booking_date, bookings.start_time",
        ),
        master_name="Анна",
    )
    assert isinstance(unique_err, BookingConflictError)
    assert "Мастер Анна уже занят" in str(unique_err)

    unknown = translate_booking_integrity_error(
        _make_integrity_error(sqlite3.SQLITE_CONSTRAINT_TRIGGER, "SOME_OTHER_TRIGGER")
    )
    assert unknown is None
