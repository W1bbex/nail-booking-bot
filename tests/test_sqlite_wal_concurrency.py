import asyncio
from datetime import date, time, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from core.models import Booking
from tests.booking_helpers import create_booking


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

    from core.booking_queries import resolve_manual_client_telegram_id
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


@pytest.mark.asyncio
async def test_process_expired_bookings_uses_begin_immediate_for_every_booking(tmp_path):
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.booking_expiration_service import process_expired_bookings
    from core.config import get_salon_now
    from core.db_transactions import configure_sqlite_engine
    from core.models import Base, Booking, Master, Service, User

    db_file = tmp_path / "exp_immediate.db"
    file_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    configure_sqlite_engine(file_engine.sync_engine)
    session_factory = async_sessionmaker(file_engine, expire_on_commit=False)

    begins: list[str] = []

    @event.listens_for(file_engine.sync_engine, "before_cursor_execute")
    def _track_begin(_conn, _cur, stmt, _params, _ctx, _many):
        upper = stmt.strip().upper()
        if upper in ("BEGIN", "BEGIN IMMEDIATE"):
            begins.append(upper)

    try:
        async with file_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as seed:
            u = User(telegram_id=999111333, full_name="Exp Client", phone="+79991113333")
            m = Master(full_name="M1", is_active=True)
            s = Service(name="S1", duration_minutes=60, price=1000, is_active=True)
            seed.add_all([u, m, s])
            await seed.flush()
            past_dl = get_salon_now() - timedelta(minutes=10)
            target_d = get_salon_now().date() + timedelta(days=3)
            seed.add_all([
                Booking(
                    client_user_id=u.id, master_id=m.id, service_id=s.id,
                    booking_date=target_d, start_time=time(10, 0), end_time=time(11, 0),
                    status="pending", assignment_deadline=past_dl,
                    client_name="C1", client_phone="+79991113333",
                ),
                Booking(
                    client_user_id=u.id, master_id=m.id, service_id=s.id,
                    booking_date=target_d, start_time=time(12, 0), end_time=time(13, 0),
                    status="pending", assignment_deadline=past_dl,
                    client_name="C2", client_phone="+79991113333",
                ),
            ])
            await seed.commit()

        async with session_factory() as session:
            begins.clear()
            processed = await process_expired_bookings(session, bot=None)
            assert processed == 2
            # Every mutation transaction must start with BEGIN IMMEDIATE (no DEFERRED fallback)
            assert begins.count("BEGIN IMMEDIATE") >= 2
    finally:
        await file_engine.dispose()


@pytest.mark.asyncio
async def test_serializable_write_logs_warning_when_staying_deferred_after_cte(tmp_path, caplog):
    import logging

    from sqlalchemy.ext.asyncio import create_async_engine

    from core.db_transactions import configure_sqlite_engine, serializable_write
    from core.models import Base

    db_file = tmp_path / "cte_deferred.db"
    file_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    configure_sqlite_engine(file_engine.sync_engine)
    session_factory = async_sessionmaker(file_engine, expire_on_commit=False)

    try:
        async with file_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            await session.execute(text("WITH x AS (SELECT 1 AS v) SELECT v FROM x"))
            with caplog.at_level(logging.WARNING, logger="nail_studio.db_transactions"):
                async with serializable_write(session, keys=("cte-key",)):
                    pass
            assert any("DEFERRED" in rec.getMessage() for rec in caplog.records)
    finally:
        await file_engine.dispose()

