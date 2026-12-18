import asyncio
import sqlite3
from datetime import date, time, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.booking_service import _is_active_slot_integrity_error, _mask_phone, create_booking
from core.models import Booking


@pytest.mark.asyncio
async def test_concurrent_double_booking_prevention(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=5)
    booking_time = time(16, 0)
    master_id = 1
    service_id = 3  # 60 min duration (16:00 to 17:00)

    results = []
    errors = []

    # Use an independent AsyncSession per concurrent task bound to the same engine
    session_factory = async_sessionmaker(db_session.bind, expire_on_commit=False)

    async def attempt_booking(client_id: int, client_name: str):
        try:
            async with session_factory() as session:
                b = (
                    await create_booking(
                        session=session,
                        client_telegram_id=client_id,
                        client_name=client_name,
                        client_phone=f"+7999000{client_id}",
                        master_id=master_id,
                        service_id=service_id,
                        booking_date=target_date,
                        start_time=booking_time,
                    )
                ).booking
                results.append(b)
        except ValueError as e:
            errors.append(str(e))

    # Run 5 simultaneous booking attempts for the same master and slot
    tasks = [
        attempt_booking(999000200 + i, f"Клиент #{i}")
        for i in range(5)
    ]
    await asyncio.gather(*tasks)

    # Exactly ONE booking must succeed
    assert len(results) == 1, f"Expected exactly 1 successful booking, got {len(results)}"
    # The other 4 attempts must be rejected
    assert len(errors) == 4, f"Expected 4 rejected attempts, got {len(errors)}"

    # All errors must explain that the time is already occupied
    for err in errors:
        assert "уже занято другим клиентом" in err

    # Verify database state has exactly 1 record
    res = await db_session.execute(
        select(Booking).where(
            Booking.master_id == master_id,
            Booking.booking_date == target_date,
            Booking.start_time == booking_time,
        )
    )
    db_bookings = res.scalars().all()
    assert len(db_bookings) == 1
    assert db_bookings[0].id == results[0].id


@pytest.mark.asyncio
async def test_unique_index_rejects_active_slot_and_allows_cancelled_slot(db_session: AsyncSession):
    """Verify DB partial unique index rejects conflicting active slots even if asyncio.Lock is bypassed."""
    await db_session.execute(text("DROP TRIGGER trg_bookings_no_overlap_insert"))
    target_date = date.today() + timedelta(days=6)
    slot_start = time(14, 0)
    slot_end = time(15, 0)

    b1 = Booking(
        client_user_id=1,
        master_id=1,
        service_id=3,
        booking_date=target_date,
        start_time=slot_start,
        end_time=slot_end,
        price=1900.0,
        status="pending",
        client_name="Клиент 1",
        client_phone="+79991112233",
    )
    db_session.add(b1)
    await db_session.commit()
    b1_id = b1.id

    # A direct conflicting insert bypasses the application lock.
    b2 = Booking(
        client_user_id=1,
        master_id=1,
        service_id=3,
        booking_date=target_date,
        start_time=slot_start,
        end_time=slot_end,
        price=1900.0,
        status="confirmed",
        client_name="Клиент 2",
        client_phone="+79994445566",
    )
    db_session.add(b2)
    with pytest.raises(IntegrityError) as failure:
        await db_session.commit()
    assert failure.value.orig.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE
    assert _is_active_slot_integrity_error(failure.value)
    await db_session.rollback()

    # Once first booking is cancelled, the partial index allows re-booking the freed slot
    b1_refreshed = (await db_session.execute(select(Booking).where(Booking.id == b1_id))).scalar_one()
    b1_refreshed.status = "cancelled_by_client"
    await db_session.commit()

    b3 = Booking(
        client_user_id=1,
        master_id=1,
        service_id=3,
        booking_date=target_date,
        start_time=slot_start,
        end_time=slot_end,
        price=1900.0,
        status="pending",
        client_name="Клиент 3",
        client_phone="+79997778899",
    )
    db_session.add(b3)
    await db_session.commit()
    assert b3.id is not None


def test_pii_phone_masking_in_logs():
    masked = _mask_phone("+7 (999) 123-45-67")
    assert "123" not in masked
    assert "45" not in masked
    assert masked == "+79***67"


@pytest.mark.asyncio
async def test_expired_bookings_releases_lock_before_network_io(db_session: AsyncSession):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, MagicMock

    from core.booking_expiration_service import process_expired_bookings
    from core.booking_lock import booking_lock

    target_date = date.today() + timedelta(days=2)
    b = Booking(
        client_user_id=1,
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(10, 0),
        end_time=time(11, 0),
        price=1000.0,
        status="pending",
        client_name="Timeout Client",
        client_phone="+79991112233",
        assignment_deadline=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    db_session.add(b)
    await db_session.commit()

    lock_held_during_io = []

    mock_bot = MagicMock()

    async def fake_send_message(*args, **kwargs):
        lock_held_during_io.append(booking_lock.locked())
        return MagicMock(message_id=999)

    mock_bot.send_message = AsyncMock(side_effect=fake_send_message)
    mock_bot.edit_message_text = AsyncMock(return_value=MagicMock())

    count = await process_expired_bookings(db_session, mock_bot)
    assert count >= 1
    assert len(lock_held_during_io) > 0, "Expected network calls to have been made"
    assert not any(lock_held_during_io), "Network I/O must NOT be executed while _booking_lock is held!"


@pytest.mark.asyncio
async def test_expired_bookings_logs_notification_errors(db_session: AsyncSession, caplog):
    import logging
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, MagicMock

    from core.booking_expiration_service import process_expired_bookings

    target_date = date.today() + timedelta(days=3)
    b = Booking(
        client_user_id=1,
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(11, 0),
        end_time=time(12, 0),
        price=1000.0,
        status="pending",
        client_name="Error Client",
        client_phone="+79991112233",
        assignment_deadline=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    db_session.add(b)
    await db_session.commit()

    mock_bot = MagicMock()
    mock_bot.send_message = AsyncMock(side_effect=RuntimeError("Telegram API down"))
    mock_bot.edit_message_text = AsyncMock(return_value=MagicMock())

    with caplog.at_level(logging.ERROR):
        count = await process_expired_bookings(db_session, mock_bot)
        assert count >= 1
        assert any("Telegram API down" in record.message or "Failed" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_resolve_manual_client_telegram_id_isolates_hash_collisions(db_session: AsyncSession, monkeypatch):
    from sqlalchemy import select

    from core.booking_service import resolve_manual_client_telegram_id
    from core.models import User

    colliding_id = -42424242

    def fake_virtual_id(phone: str, salt: str = "") -> int:
        if not salt:
            return colliding_id
        return colliding_id - int(salt)

    monkeypatch.setattr("core.booking_service.deterministic_virtual_telegram_id", fake_virtual_id)

    target_date = date.today() + timedelta(days=4)
    tg1 = await resolve_manual_client_telegram_id(db_session, "+79001112233")
    b1 = (
        await create_booking(
            session=db_session,
            client_telegram_id=tg1,
            client_name="Client One",
            client_phone="+79001112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(10, 0),
            ignore_lead_time=True,
        )
    ).booking

    tg2 = await resolve_manual_client_telegram_id(db_session, "+79004445566")
    assert tg2 != tg1
    assert tg2 < 0

    b2 = (
        await create_booking(
            session=db_session,
            client_telegram_id=tg2,
            client_name="Client Two",
            client_phone="+79004445566",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(12, 0),
            ignore_lead_time=True,
        )
    ).booking

    assert b1.client_user_id != b2.client_user_id
    u1 = (await db_session.execute(select(User).where(User.id == b1.client_user_id))).scalar_one()
    u2 = (await db_session.execute(select(User).where(User.id == b2.client_user_id))).scalar_one()
    assert u1.full_name == "Client One"
    assert u1.phone == "+79001112233"
    assert u2.full_name == "Client Two"
    assert u2.phone == "+79004445566"

    with pytest.raises(ValueError, match="Конфликт виртуального профиля"):
        await create_booking(
            session=db_session,
            client_telegram_id=tg1,
            client_name="Impostor",
            client_phone="+79004445566",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(14, 0),
            ignore_lead_time=True,
        )


@pytest.mark.asyncio
async def test_claim_and_reassign_handle_slot_integrity_error_cleanly(db_session: AsyncSession, monkeypatch):
    """claim_booking_by_master and admin_reassign_booking must rollback and report slot conflict on IntegrityError."""
    from core.booking_assignment_service import admin_reassign_booking, claim_booking_by_master
    from core.models import Master

    target_date = date.today() + timedelta(days=7)
    m2 = await db_session.get(Master, 2)
    m2.telegram_id = 888999
    await db_session.commit()

    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999123456,
            client_name="Клиент",
            client_phone="+79001234567",
            master_id=0,
            service_id=1,
            booking_date=target_date,
            start_time=time(15, 0),
            ignore_lead_time=True,
        )
    ).booking

    original_error = sqlite3.IntegrityError("BOOKING_MASTER_INTERVAL_OVERLAP")
    original_error.sqlite_errorcode = sqlite3.SQLITE_CONSTRAINT_TRIGGER
    slot_err = IntegrityError("UPDATE bookings ...", {}, original_error)

    async def fail_commit():
        raise slot_err

    monkeypatch.setattr(db_session, "commit", fail_commit)
    booking_id = booking.id

    claim_res = await claim_booking_by_master(db_session, booking_id, master_telegram_id=888999)
    assert claim_res.ok is False
    assert claim_res.booking is None
    assert "другая запись" in claim_res.message

    with pytest.raises(ValueError, match="уже занят"):
        await admin_reassign_booking(db_session, booking_id, new_master_id=2, admin_telegram_id=5568814893)


@pytest.mark.asyncio
async def test_db_trigger_blocks_same_client_overlap_across_masters(db_session: AsyncSession):
    from core.models import Booking

    target_date = date.today() + timedelta(days=8)
    first = (
        await create_booking(
            session=db_session,
            client_telegram_id=999555001,
            client_name="Клиентка Триггер",
            client_phone="+79005550001",
            master_id=1,
            service_id=1,  # 90 min (12:00 - 13:30)
            booking_date=target_date,
            start_time=time(12, 0),
        )
    ).booking

    client_uid = first.client_user_id
    overlapping = Booking(
        client_user_id=client_uid,
        master_id=2,
        service_id=2,  # 30 min (13:00 - 13:30)
        booking_date=target_date,
        start_time=time(13, 0),
        end_time=time(13, 30),
        price=1000,
        status="pending",
        client_name="Клиентка Триггер",
        client_phone="+79005550001",
    )
    db_session.add(overlapping)
    with pytest.raises(IntegrityError, match="BOOKING_CLIENT_INTERVAL_OVERLAP"):
        await db_session.commit()
    await db_session.rollback()

    non_overlapping = Booking(
        client_user_id=client_uid,
        master_id=2,
        service_id=2,
        booking_date=target_date,
        start_time=time(15, 0),
        end_time=time(15, 30),
        price=1000,
        status="pending",
        client_name="Клиентка Триггер",
        client_phone="+79005550001",
    )
    db_session.add(non_overlapping)
    await db_session.commit()

    # Moving the second booking onto an overlapping interval via UPDATE must also fail
    non_overlapping.start_time = time(12, 30)
    non_overlapping.end_time = time(13, 0)
    with pytest.raises(IntegrityError, match="BOOKING_CLIENT_INTERVAL_OVERLAP"):
        await db_session.commit()
    await db_session.rollback()


@pytest.mark.asyncio
async def test_create_booking_maps_client_overlap_trigger_to_conflict_error(
    db_session: AsyncSession, monkeypatch
):
    from sqlalchemy import select

    from core.exceptions import BookingConflictError
    from core.models import User

    target_date = date.today() + timedelta(days=9)
    await create_booking(
        session=db_session,
        client_telegram_id=999555002,
        client_name="Клиентка Гонка",
        client_phone="+79005550002",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(10, 0),
    )
    existing_user = (
        await db_session.execute(select(User).where(User.telegram_id == 999555002))
    ).scalar_one()

    # Simulate another worker bypassing Python overlap check concurrently
    async def bypass_overlap_check(*args, **kwargs):
        return existing_user

    monkeypatch.setattr("core.booking_service._ensure_client_has_no_overlap", bypass_overlap_check)

    with pytest.raises(BookingConflictError, match="уже есть активная запись"):
        await create_booking(
            session=db_session,
            client_telegram_id=999555002,
            client_name="Клиентка Гонка",
            client_phone="+79005550002",
            master_id=2,
            service_id=2,
            booking_date=target_date,
            start_time=time(10, 30),
        )


@pytest.mark.asyncio
async def test_independent_dates_acquire_distinct_locks_without_blocking(tmp_path):
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.db_transactions import configure_sqlite_engine, date_lock_key, serializable_write
    from core.models import Base

    db_file = tmp_path / "independent_dates.db"
    file_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    configure_sqlite_engine(file_engine.sync_engine)
    async with file_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(file_engine, expire_on_commit=False)
    date_a = date.today() + timedelta(days=3)
    date_b = date.today() + timedelta(days=4)
    entered_a = asyncio.Event()
    entered_b = asyncio.Event()
    release_a = asyncio.Event()

    async def hold_date_a() -> None:
        async with session_factory() as s_a:
            async with serializable_write(s_a, keys=(date_lock_key(date_a),)):
                entered_a.set()
                await release_a.wait()

    async def enter_date_b() -> None:
        await entered_a.wait()
        from core.db_transactions import transaction_manager

        async with transaction_manager.scoped_lock(keys=(date_lock_key(date_b),)):
            entered_b.set()

    try:
        t_a = asyncio.create_task(hold_date_a())
        t_b = asyncio.create_task(enter_date_b())
        await asyncio.wait_for(entered_b.wait(), timeout=2.0)
        assert entered_b.is_set()
        release_a.set()
        await asyncio.gather(t_a, t_b)
    finally:
        await file_engine.dispose()


def _mp_booking_worker(
    base_dir_str: str,
    db_path_str: str,
    slot_date_iso: str,
    client_id: int,
    master_id: int,
    service_id: int,
) -> tuple[str, str]:
    import os
    from pathlib import Path

    os.environ["NAIL_BASE_DIR"] = base_dir_str
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from core.booking_service import create_booking
    from core.db_transactions import configure_sqlite_engine
    from core.exceptions import BookingConflictError

    async def _run() -> tuple[str, str]:
        eng = create_async_engine(f"sqlite+aiosqlite:///{Path(db_path_str).as_posix()}")
        configure_sqlite_engine(eng.sync_engine)
        sm = async_sessionmaker(eng, expire_on_commit=False)
        try:
            async with sm() as s:
                res = await create_booking(
                    session=s,
                    client_telegram_id=client_id,
                    client_name=f"MP Client {client_id}",
                    client_phone=f"+7999{client_id % 10000000:07d}",
                    master_id=master_id,
                    service_id=service_id,
                    booking_date=date.fromisoformat(slot_date_iso),
                    start_time=time(14, 0),
                )
                return ("ok", str(res.booking.id))
        except BookingConflictError as exc:
            return ("conflict", str(exc))
        except Exception as exc:
            return ("error", repr(exc))
        finally:
            await eng.dispose()

    return asyncio.run(_run())


def test_multiprocess_sqlite_wal_prevents_double_booking(tmp_path):
    import json
    import multiprocessing

    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    cfg = {
        "salon": {"name": "Nail Atelier", "timezone": "Europe/Moscow"},
        "server": {"host": "127.0.0.1", "port": 8080},
        "booking": {
            "slot_step_minutes": 30,
            "work_start_hour": 10,
            "work_end_hour": 21,
            "horizon_days": 14,
            "allow_client_cancel_hours": 2,
            "min_lead_minutes": 30,
        },
        "admin_telegram_ids": [],
        "initial_masters": [],
        "initial_services": [],
    }
    (runtime_dir / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    (runtime_dir / ".env").write_text("BOT_TOKEN=123456789:AAFakeTestToken\n", encoding="utf-8")

    db_file = tmp_path / "mp_studio.db"

    async def _seed_db() -> None:
        from sqlalchemy.ext.asyncio import create_async_engine

        from core.db_transactions import configure_sqlite_engine
        from core.models import Base, Master, Service

        eng = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
        configure_sqlite_engine(eng.sync_engine)
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sm = async_sessionmaker(eng, expire_on_commit=False)
        async with sm() as s:
            s.add(Master(id=1, full_name="Мастер 1", specialization="Топ", experience_years=5, is_active=True))
            s.add(Service(id=1, category="Маникюр", name="Комплекс", duration_minutes=60, price=2000, is_active=True))
            await s.commit()
        await eng.dispose()

    asyncio.run(_seed_db())

    ctx = multiprocessing.get_context("spawn")
    conflict_day = (date.today() + timedelta(days=5)).isoformat()
    with ctx.Pool(processes=4) as pool:
        same_slot_outcomes = pool.starmap(
            _mp_booking_worker,
            [
                (str(runtime_dir), str(db_file), conflict_day, 999100001 + i, 1, 1)
                for i in range(4)
            ],
        )
        distinct_days = [(date.today() + timedelta(days=6 + i)).isoformat() for i in range(4)]
        distinct_outcomes = pool.starmap(
            _mp_booking_worker,
            [
                (str(runtime_dir), str(db_file), distinct_days[i], 999200001 + i, 1, 1)
                for i in range(4)
            ],
        )

    assert [k for k, _ in same_slot_outcomes].count("ok") == 1, same_slot_outcomes
    assert [k for k, _ in same_slot_outcomes].count("conflict") == 3, same_slot_outcomes
    assert [k for k, _ in same_slot_outcomes].count("error") == 0, same_slot_outcomes
    assert [k for k, _ in distinct_outcomes].count("ok") == 4, distinct_outcomes
    assert [k for k, _ in distinct_outcomes].count("error") == 0, distinct_outcomes


@pytest.mark.asyncio
async def test_fastapi_write_routes_emit_begin_immediate_on_file_sqlite(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    from api.app import app
    from core.database import get_db
    from core.db_transactions import configure_sqlite_engine
    from core.models import Base, Master, Service, User

    db_file = tmp_path / "fastapi_wal.db"
    file_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    configure_sqlite_engine(file_engine.sync_engine)

    begins: list[str] = []

    @event.listens_for(file_engine.sync_engine, "before_cursor_execute")
    def _record_begins(_conn, _cursor, statement, _params, _ctx, _executemany):
        upper = statement.strip().upper()
        if upper.startswith("BEGIN"):
            begins.append(upper)

    async with file_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(file_engine, expire_on_commit=False)
    async with session_factory() as seed_session:
        seed_session.add(
            Master(id=1, full_name="Мастер 1", specialization="Топ", experience_years=5, is_active=True)
        )
        seed_session.add(
            Service(id=1, category="Маникюр", name="Комплекс", duration_minutes=60, price=2000, is_active=True)
        )
        seed_session.add(
            User(id=1, telegram_id=999000101, full_name="Тестовый клиент", phone="+79991112233", role="client")
        )
        seed_session.add(
            User(id=2, telegram_id=5568814893, full_name="Администратор", phone="+79998887766", role="admin")
        )
        await seed_session.commit()

    async def override_get_db():
        async with session_factory() as session:
            yield session

    target_date = (date.today() + timedelta(days=5)).isoformat()
    mock_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=101)),
        edit_message_text=AsyncMock(),
    )
    old_bot = getattr(app.state, "bot", None)
    app.state.bot = mock_bot
    app.dependency_overrides[get_db] = override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as ac:
            begins.clear()
            resp = await ac.post(
                "/api/bookings",
                headers={"X-Dev-User-Id": "999000101"},
                json={
                    "master_id": 1,
                    "service_id": 1,
                    "date": target_date,
                    "start_time": "12:00",
                    "client_name": "Тестовый клиент",
                    "client_phone": "+79991112233",
                },
            )
            assert resp.status_code == 200, resp.text
            assert "BEGIN IMMEDIATE" in begins, begins

            begins.clear()
            manual_resp = await ac.post(
                "/api/admin/manual-booking",
                headers={"X-Dev-User-Id": "5568814893"},
                json={
                    "master_id": 1,
                    "service_id": 1,
                    "date": target_date,
                    "start_time": "15:00",
                    "client_name": "Ручной клиент",
                    "client_phone": "+79995556677",
                },
            )
            assert manual_resp.status_code == 200, manual_resp.text
            assert "BEGIN IMMEDIATE" in begins, begins
    finally:
        app.state.bot = old_bot
        app.dependency_overrides.clear()
        await file_engine.dispose()


@pytest.mark.asyncio
async def test_begin_immediate_upgrades_readonly_autobegin_and_preserves_flushed_writes(tmp_path):
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.db_transactions import configure_sqlite_engine, serializable_write
    from core.models import Base, Master

    db_file = tmp_path / "upgrade_tx.db"
    file_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    configure_sqlite_engine(file_engine.sync_engine)

    begins: list[str] = []

    @event.listens_for(file_engine.sync_engine, "before_cursor_execute")
    def _record_begins(_conn, _cursor, statement, _params, _ctx, _executemany):
        upper = statement.strip().upper()
        if upper.startswith("BEGIN"):
            begins.append(upper)

    async with file_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(file_engine, expire_on_commit=False)
    try:
        # Part A: read-only DEFERRED autobegin is rolled back cleanly and upgraded to BEGIN IMMEDIATE
        async with session_factory() as session:
            begins.clear()
            await session.execute(select(Master))
            assert session.in_transaction()
            assert begins == ["BEGIN"]

            async with serializable_write(session, keys=("date:2026-12-20",)):
                conn = await session.connection()
                assert conn.info.get("sqlite_begin_mode") == "IMMEDIATE"
                assert "BEGIN IMMEDIATE" in begins

        # Part B: flushed uncommitted write in the session MUST NOT be rolled back
        async with session_factory() as session:
            begins.clear()
            session.add(
                Master(full_name="Flushed Master", specialization="Топ", experience_years=4, is_active=True)
            )
            await session.flush()

            async with serializable_write(session, exclusive=True):
                await session.commit()

        async with session_factory() as verify_session:
            saved = (
                await verify_session.execute(select(Master).where(Master.full_name == "Flushed Master"))
            ).scalar_one_or_none()
            assert saved is not None
    finally:
        await file_engine.dispose()


@pytest.mark.asyncio
async def test_keyed_async_lock_manager_rw_gate_cancellation_and_weakref_cleanup():
    import gc

    from core.db_transactions import KeyedAsyncLockManager

    manager = KeyedAsyncLockManager()

    # 1. Distinct keys run concurrently; identical key serializes
    entered_distinct = [asyncio.Event(), asyncio.Event()]
    release_distinct = asyncio.Event()

    async def hold_key(idx: int, key: str) -> None:
        async with manager.scoped_lock(keys=(key,)):
            entered_distinct[idx].set()
            await release_distinct.wait()

    t1 = asyncio.create_task(hold_key(0, "date:2026-12-21"))
    t2 = asyncio.create_task(hold_key(1, "date:2026-12-22"))
    await asyncio.wait_for(asyncio.gather(entered_distinct[0].wait(), entered_distinct[1].wait()), timeout=2.0)
    release_distinct.set()
    await asyncio.gather(t1, t2)

    events: list[str] = []
    shared_entered = asyncio.Event()
    release_shared = asyncio.Event()
    exclusive_waiting = asyncio.Event()
    exclusive_entered = asyncio.Event()

    async def shared_holder() -> None:
        async with manager.scoped_lock(keys=("date:2026-12-23",)):
            events.append("shared1_enter")
            shared_entered.set()
            await release_shared.wait()
            events.append("shared1_exit")

    async def exclusive_holder() -> None:
        await shared_entered.wait()
        exclusive_waiting.set()
        await manager.acquire_exclusive()
        try:
            events.append("exclusive_enter")
            exclusive_entered.set()
            assert manager.is_exclusive_locked()
        finally:
            events.append("exclusive_exit")
            manager.release_exclusive()

    async def blocked_shared() -> None:
        await exclusive_waiting.wait()
        await asyncio.sleep(0.02)
        assert not manager.is_exclusive_locked()
        async with manager.scoped_lock(keys=("date:2026-12-23",)):
            events.append("shared2_enter")

    sh_task = asyncio.create_task(shared_holder())
    ex_task = asyncio.create_task(exclusive_holder())
    sh2_task = asyncio.create_task(blocked_shared())

    await shared_entered.wait()
    await exclusive_waiting.wait()
    await asyncio.sleep(0.04)
    assert not exclusive_entered.is_set()
    release_shared.set()
    await asyncio.gather(sh_task, ex_task, sh2_task)
    assert events == [
        "shared1_enter",
        "shared1_exit",
        "exclusive_enter",
        "exclusive_exit",
        "shared2_enter",
    ]
    assert not manager.is_exclusive_locked()

    # 3. Cancellation while waiting on a second key cleans up the first lock and active_shared
    first_key_locked = asyncio.Event()
    release_first_key = asyncio.Event()
    holder_a = asyncio.Event()
    release_b = asyncio.Event()

    async def hold_b() -> None:
        async with manager.scoped_lock(keys=("b",)):
            first_key_locked.set()
            await release_b.wait()

    async def waiter_ab() -> None:
        await first_key_locked.wait()
        holder_a.set()
        async with manager.scoped_lock(keys=("a", "b")):
            await release_first_key.wait()

    tb = asyncio.create_task(hold_b())
    tab = asyncio.create_task(waiter_ab())
    await holder_a.wait()
    await asyncio.sleep(0.02)
    tab.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tab

    release_b.set()
    await tb

    # Both "a" and "b" are unlocked and active_shared returned to 0
    async with manager.scoped_lock(keys=("a", "b")):
        pass
    assert manager._state().active_shared == 0

    gc.collect()
    assert len(manager._state().key_locks) == 0


@pytest.mark.asyncio
async def test_sqlite_tx_write_tracking_for_cte_comments_pragma_and_mixed_queries(tmp_path):
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.db_transactions import configure_sqlite_engine, serializable_write
    from core.models import Base, Master

    db_file = tmp_path / "write_tracking.db"
    file_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    configure_sqlite_engine(file_engine.sync_engine)

    begins: list[str] = []

    from sqlalchemy import event

    @event.listens_for(file_engine.sync_engine, "before_cursor_execute")
    def _record_begins(_conn, _cursor, statement, _params, _ctx, _executemany):
        upper = statement.strip().upper()
        if upper.startswith("BEGIN"):
            begins.append(upper)

    async with file_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(file_engine, expire_on_commit=False)
    try:
        # 1. Pure SELECT stays read-only and upgrades cleanly to BEGIN IMMEDIATE
        async with session_factory() as session:
            begins.clear()
            await session.execute(select(Master))
            conn = await session.connection()
            assert conn.info.get("sqlite_tx_has_writes") is False
            async with serializable_write(session, keys=("date:2026-12-24",)):
                conn = await session.connection()
                assert conn.info.get("sqlite_begin_mode") == "IMMEDIATE"
                assert "BEGIN IMMEDIATE" in begins

        # 2. CTE, leading comments, and PRAGMA fail safe (sqlite_tx_has_writes=True, no auto-rollback)
        for sql in (
            "WITH cte AS (SELECT 1 AS v) SELECT v FROM cte",
            "/* leading comment */ SELECT 1",
            "-- line comment\nSELECT 1",
            "PRAGMA user_version",
        ):
            async with session_factory() as session:
                begins.clear()
                await session.execute(text(sql))
                conn = await session.connection()
                assert conn.info.get("sqlite_tx_has_writes") is True, sql
                async with serializable_write(session, keys=("date:2026-12-24",)):
                    assert "BEGIN IMMEDIATE" not in begins, sql
                await session.rollback()

        # 3. Mixed read + write preserves flushed changes inside serializable_write
        async with session_factory() as session:
            await session.execute(select(Master))
            session.add(Master(full_name="Mixed Tx Master", specialization="Топ", experience_years=2, is_active=True))
            await session.flush()
            conn = await session.connection()
            assert conn.info.get("sqlite_tx_has_writes") is True
            async with serializable_write(session, exclusive=True):
                await session.commit()

        async with session_factory() as verify_session:
            saved = (
                await verify_session.execute(select(Master).where(Master.full_name == "Mixed Tx Master"))
            ).scalar_one_or_none()
            assert saved is not None
    finally:
        await file_engine.dispose()


@pytest.mark.asyncio
async def test_serializable_write_rolls_back_on_unhandled_exception(tmp_path):
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.db_transactions import configure_sqlite_engine, serializable_write
    from core.models import Base, Master

    db_file = tmp_path / "rollback_on_exc.db"
    file_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    configure_sqlite_engine(file_engine.sync_engine)

    async with file_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(file_engine, expire_on_commit=False)
    try:
        async with session_factory() as s1:
            with pytest.raises(RuntimeError, match="boom"):
                async with serializable_write(s1, keys=("date:2026-12-25",)):
                    s1.add(Master(full_name="Uncommitted Master", specialization="", experience_years=1, is_active=True))
                    await s1.flush()
                    raise RuntimeError("boom")
            assert not s1.in_transaction()

        async with session_factory() as s2:
            leaked = (
                await s2.execute(select(Master).where(Master.full_name == "Uncommitted Master"))
            ).scalar_one_or_none()
            assert leaked is None
            async with serializable_write(s2, keys=("date:2026-12-25",)):
                conn = await s2.connection()
                assert conn.info.get("sqlite_begin_mode") == "IMMEDIATE"
    finally:
        await file_engine.dispose()


@pytest.mark.asyncio
async def test_file_sqlite_wal_concurrent_writes_and_mass_cancellation(tmp_path):
    import gc

    from sqlalchemy.ext.asyncio import create_async_engine

    from core.config import get_salon_now
    from core.db_transactions import configure_sqlite_engine, serializable_write, transaction_manager
    from core.exceptions import BookingConflictError
    from core.models import Base, Master, Service

    db_file = tmp_path / "wal_stress.db"
    file_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    configure_sqlite_engine(file_engine.sync_engine)

    async with file_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(file_engine, expire_on_commit=False)
    try:
        async with session_factory() as seed_session:
            seed_session.add(Master(id=1, full_name="Стресс Мастер", specialization="Топ", experience_years=5, is_active=True))
            seed_session.add(Service(id=1, category="Маникюр", name="Стресс Услуга", duration_minutes=60, price=1500, is_active=True))
            await seed_session.commit()

        target_date = get_salon_now().date() + timedelta(days=5)

        async def try_create(idx: int) -> Booking:
            async with session_factory() as s:
                return (
                    await create_booking(
                        session=s,
                        client_telegram_id=998000100 + idx,
                        client_name=f"Стресс Клиент {idx}",
                        client_phone=f"+799911100{idx:02d}",
                        master_id=1,
                        service_id=1,
                        booking_date=target_date,
                        start_time=time(12, 0),
                    )
                ).booking

        outcomes = await asyncio.gather(*(try_create(i) for i in range(10)), return_exceptions=True)
        successes = [item for item in outcomes if isinstance(item, Booking)]
        conflicts = [item for item in outcomes if isinstance(item, BookingConflictError)]
        other_errors = [item for item in outcomes if not isinstance(item, (Booking, BookingConflictError))]
        assert other_errors == []
        assert len(successes) == 1
        assert len(conflicts) == 9

        # Mass cancellation of in-flight keyed + exclusive tasks leaves lock state clean
        async def _run_mass_cancellation() -> None:
            gate = asyncio.Event()
            holder_entered = asyncio.Event()

            async def holder() -> None:
                async with session_factory() as s:
                    async with serializable_write(s, keys=("stress-k1", "stress-k2")):
                        holder_entered.set()
                        await gate.wait()

            async def waiter(key: str, *, excl: bool = False) -> None:
                async with session_factory() as s:
                    async with serializable_write(s, keys=() if excl else (key,), exclusive=excl):
                        await asyncio.sleep(0.01)

            holder_task = asyncio.create_task(holder())
            await holder_entered.wait()
            waiter_tasks = [
                asyncio.create_task(waiter("stress-k1")),
                asyncio.create_task(waiter("stress-k2")),
                asyncio.create_task(waiter("", excl=True)),
                asyncio.create_task(waiter("stress-k1")),
                asyncio.create_task(waiter("stress-k2")),
            ]
            await asyncio.sleep(0.02)
            for task in waiter_tasks[:3]:
                task.cancel()
            gate.set()

            waiter_results = await asyncio.gather(holder_task, *waiter_tasks, return_exceptions=True)
            assert not isinstance(waiter_results[0], BaseException)
            for cancelled_res in waiter_results[1:4]:
                assert isinstance(cancelled_res, asyncio.CancelledError)
            for finished_res in waiter_results[4:]:
                assert not isinstance(finished_res, BaseException)

        await _run_mass_cancellation()
        # Yield once so asyncio.gather's wakeup Handle exits _run_once and releases Task tracebacks
        await asyncio.sleep(0)

        assert not transaction_manager.is_exclusive_locked()
        assert transaction_manager._state().active_shared == 0
        gc.collect()
        assert len(transaction_manager._state().key_locks) == 0

        # Subsequent write on the same file SQLite DB works normally
        async with session_factory() as final_session:
            follow_up = (
                await create_booking(
                    session=final_session,
                    client_telegram_id=998000999,
                    client_name="Финал Клиент",
                    client_phone="+79991119999",
                    master_id=1,
                    service_id=1,
                    booking_date=target_date,
                    start_time=time(14, 0),
                )
            ).booking
            assert follow_up.id is not None
    finally:
        await file_engine.dispose()


@pytest.mark.asyncio
async def test_unblock_and_manual_client_resolver_do_not_leave_deferred_tx(tmp_path):
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.booking_service import resolve_manual_client_telegram_id
    from core.config import get_salon_now
    from core.db_transactions import configure_sqlite_engine
    from core.models import Base, Master
    from core.schedule_service import block_time_interval, unblock_time_interval

    db_file = tmp_path / "peek_tx.db"
    file_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    configure_sqlite_engine(file_engine.sync_engine)

    begins_by_conn: dict[int, list[str]] = {}

    @event.listens_for(file_engine.sync_engine, "before_cursor_execute")
    def _record_begins(conn, _cursor, statement, _params, _ctx, _executemany):
        upper = statement.strip().upper()
        if upper.startswith("BEGIN"):
            begins_by_conn.setdefault(id(conn), []).append(upper)

    async with file_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(file_engine, expire_on_commit=False)
    try:
        async with session_factory() as seed_session:
            seed_session.add(Master(id=1, full_name="Мастер Блока", specialization="", experience_years=3, is_active=True))
            await seed_session.commit()

        async with session_factory() as session:
            virtual_id = await resolve_manual_client_telegram_id(session, "+79990001122")
            assert virtual_id < 0
            assert not session.in_transaction()

        block_date = get_salon_now().date() + timedelta(days=2)
        async with session_factory() as session:
            interval = await block_time_interval(
                session,
                master_id=1,
                block_date=block_date,
                start_time=time(13, 0),
                end_time=time(14, 0),
                reason="Обед",
            )

        async with session_factory() as session:
            begins_by_conn.clear()
            await unblock_time_interval(session, interval.id)
            immediate_conns = [stmts for stmts in begins_by_conn.values() if "BEGIN IMMEDIATE" in stmts]
            assert immediate_conns == [["BEGIN IMMEDIATE"]]
    finally:
        await file_engine.dispose()
