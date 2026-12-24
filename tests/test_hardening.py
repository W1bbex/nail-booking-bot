import os
from datetime import datetime, time, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.backup import backup_sqlite_database, cleanup_old_backups, get_backup_stats
from core.catalog_service import update_service_price
from core.config import get_salon_now, settings
from core.models import Booking, Service
from tests.booking_helpers import create_booking


@pytest.mark.asyncio
async def test_booking_slot_step_validation(db_session: AsyncSession):
    """Verify create_booking enforces slot_step_minutes (e.g. 30 min)"""
    target_date = get_salon_now().date() + timedelta(days=2)

    # 1. Non-multiple minutes (e.g. 14:17) must fail
    with pytest.raises(ValueError, match="кратно шагу слота"):
        await create_booking(
            session=db_session,
            client_telegram_id=111222,
            client_name="Тест Слот",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(14, 17),
        )

    # 2. Non-zero seconds must fail
    with pytest.raises(ValueError, match="кратно шагу слота"):
        await create_booking(
            session=db_session,
            client_telegram_id=111222,
            client_name="Тест Слот",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(14, 30, 15),
        )

    # 3. Aligned slot (e.g. 14:30) must succeed
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=111222,
            client_name="Тест Слот Успех",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(14, 30),
        )
    ).booking
    assert booking.id is not None
    assert booking.start_time == time(14, 30)


@pytest.mark.asyncio
async def test_booking_horizon_validation(db_session: AsyncSession):
    """Verify create_booking rejects dates beyond horizon_days (14 days)"""
    horizon = int(settings.booking.get("horizon_days", 14))
    now_date = get_salon_now().date()
    far_future_date = now_date + timedelta(days=horizon + 5)

    with pytest.raises(ValueError, match="максимум на 14 дней вперед"):
        await create_booking(
            session=db_session,
            client_telegram_id=333444,
            client_name="Тест Горизонт",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=far_future_date,
            start_time=time(12, 0),
        )


@pytest.mark.asyncio
async def test_booking_price_snapshot_immutability(db_session: AsyncSession):
    """
    Verify booking captures service.price at creation time,
    and subsequent service price changes do NOT mutate the booking's price.
    """
    target_date = get_salon_now().date() + timedelta(days=3)

    # Service 1 initial price is 2400.0
    service = (await db_session.execute(select(Service).where(Service.id == 1))).scalar_one()
    initial_price = service.price
    assert initial_price > 0

    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=555666,
            client_name="Тест Снапшот Цены",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(11, 0),
        )
    ).booking
    assert booking.price == initial_price

    # Admin changes service price from 2400 to 3500
    new_price = 3500.0
    settings.admin_telegram_ids.append(999)
    try:
        updated_service = await update_service_price(db_session, service_id=1, new_price=new_price, admin_telegram_id=999)
        assert updated_service.price == new_price
    finally:
        if 999 in settings.admin_telegram_ids:
            settings.admin_telegram_ids.remove(999)

    # Reload booking from DB and ensure booking.price is STILL initial_price
    reloaded_booking = (await db_session.execute(select(Booking).where(Booking.id == booking.id))).scalar_one()
    assert reloaded_booking.price == initial_price
    assert reloaded_booking.price != updated_service.price


def test_sqlite_backup_rotation_limits(tmp_path: Path):
    """
    Verify cleanup_old_backups strictly enforces max_backups limit
    and prunes oldest files first, preventing unbounded growth.
    """
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    # Generate 10 dummy backup files with different timestamps
    files = []
    base_time = datetime(2026, 11, 1, 10, 0, 0).timestamp()
    for i in range(10):
        f = backup_dir / f"studio_2026110{i}_120000.db"
        f.write_text(f"dummy db content {i}")
        # Artificially set file modification times
        os.utime(f, (base_time + i * 3600, base_time + i * 3600))
        files.append(f)

    # Clean up keeping only 4 backups
    removed = cleanup_old_backups(backup_dir, max_backups=4)
    assert len(removed) == 6

    remaining = sorted(backup_dir.glob("studio_*.db"))
    assert len(remaining) == 4

    # The remaining 4 must be the 4 newest ones (indices 6, 7, 8, 9)
    expected_newest = [f"studio_2026110{i}_120000.db" for i in range(6, 10)]
    assert [p.name for p in remaining] == expected_newest

    # Verify get_backup_stats works
    stats = get_backup_stats(backup_dir)
    assert stats["count"] == 4
    assert stats["latest"]["name"] == "studio_20261109_120000.db"


def test_sqlite_backup_concurrent_calls_do_not_collide(tmp_path: Path):
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor

    db_file = tmp_path / "studio.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO t (v) VALUES ('ok')")
    conn.commit()
    conn.close()

    backup_dir = tmp_path / "backups"
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(backup_sqlite_database, db_file, backup_dir, 7)
        f2 = pool.submit(backup_sqlite_database, db_file, backup_dir, 7)
        r1, r2 = f1.result(timeout=15), f2.result(timeout=15)

    assert r1 is not None and r1.exists()
    assert r2 is not None and r2.exists()
    assert r1 != r2
    assert get_backup_stats(backup_dir)["count"] == 2


@pytest.mark.asyncio
async def test_backup_handles_mkdir_mkstemp_oserror_and_loop_keeps_running(tmp_path: Path, monkeypatch):
    import asyncio
    import sqlite3

    import core.backup as backup_mod

    db_file = tmp_path / "studio.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    def failing_mkdir(self, *args, **kwargs):
        raise PermissionError("Read-only backup mount")

    monkeypatch.setattr(Path, "mkdir", failing_mkdir)
    assert backup_sqlite_database(db_file, tmp_path / "ro_backups") is None

    monkeypatch.undo()
    monkeypatch.setattr(
        backup_mod.tempfile,
        "mkstemp",
        lambda **_kwargs: (_ for _ in ()).throw(OSError("No space left")),
    )
    assert backup_sqlite_database(db_file, tmp_path / "full_backups") is None

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    calls = 0

    def flaky_backup(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("Transient disk error")
        loop.call_soon_threadsafe(stop_event.set)
        return db_file

    monkeypatch.setattr(backup_mod, "backup_sqlite_database", flaky_backup)
    real_wait_for = asyncio.wait_for

    async def fast_wait_for(aw, timeout=None):
        return await real_wait_for(aw, timeout=0.01)

    monkeypatch.setattr(backup_mod.asyncio, "wait_for", fast_wait_for)
    await real_wait_for(backup_mod.database_backup_loop(stop_event, interval_hours=1), timeout=2.0)
    assert calls >= 2


def test_backup_preserves_data_under_hash_directory_and_isolates_rotation_errors(tmp_path: Path, monkeypatch):
    import sqlite3

    import core.backup as backup_mod

    salon_dir = tmp_path / "Salon #1"
    salon_dir.mkdir()
    db_file = salon_dir / "studio.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE visits (id INTEGER PRIMARY KEY, client_name TEXT)")
    conn.execute("INSERT INTO visits (client_name) VALUES ('Алиса')")
    conn.commit()
    conn.close()

    backup_dir = salon_dir / "backups"
    snap = backup_sqlite_database(db_file, backup_dir)
    assert snap is not None and snap.exists()
    assert not (tmp_path / "Salon ").exists()

    verify_conn = sqlite3.connect(str(snap))
    try:
        rows = verify_conn.execute("SELECT client_name FROM visits").fetchall()
    finally:
        verify_conn.close()
    assert rows == [("Алиса",)]

    # Vanished file during stat inside cleanup_old_backups must not raise
    stale = backup_dir / "studio_vanished.db"
    stale.write_text("x", encoding="utf-8")
    real_stat = Path.stat

    def flaky_stat(self, *args, **kwargs):
        if self.name == "studio_vanished.db":
            raise FileNotFoundError("vanished during rotation")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)
    cleanup_old_backups(backup_dir, max_backups=1)
    monkeypatch.undo()

    # Rotation failure after snapshot creation must still return saved snapshot path
    monkeypatch.setattr(
        backup_mod,
        "cleanup_old_backups",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("Permission denied on old backup")),
    )
    snap2 = backup_sqlite_database(db_file, backup_dir)
    assert snap2 is not None and snap2.exists()


def test_corrupted_backup_fails_quick_check_and_lock_prefers_os_lock(tmp_path: Path, monkeypatch):
    import sqlite3

    import core.backup as backup_mod
    from core.lock import SingleInstanceLock

    db_file = tmp_path / "studio.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO t DEFAULT VALUES")
    conn.commit()
    conn.close()

    backup_dir = tmp_path / "backups"
    good_snap = backup_sqlite_database(db_file, backup_dir, max_backups=1)
    assert good_snap is not None and good_snap.exists()

    # Simulate backup copy failing PRAGMA quick_check
    real_connect = backup_mod.sqlite3.connect

    class CorruptCheckConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args, **kwargs):
            if "PRAGMA quick_check" in sql:
                class BadCur:
                    def fetchone(self):
                        return ("*** in database main *** corruption",)
                return BadCur()
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, item):
            return getattr(self._inner, item)

    def wrapped_connect(target, *args, **kwargs):
        c = real_connect(target, *args, **kwargs)
        if str(target).endswith(".tmp"):
            return CorruptCheckConn(c)
        return c

    monkeypatch.setattr(backup_mod.sqlite3, "connect", wrapped_connect)
    # Must fail, leave no corrupted backup, and keep existing good backup untouched
    assert backup_sqlite_database(db_file, backup_dir, max_backups=1) is None
    assert [p.name for p in backup_dir.glob("studio_*.db")] == [good_snap.name]

    # SingleInstanceLock must trust successful exclusive OS lock even when stale PID is reused
    lock_path = tmp_path / "bot.lock"
    lock_path.write_text("999999", encoding="utf-8")
    lock = SingleInstanceLock(lock_path)
    monkeypatch.setattr(lock, "_is_pid_running", lambda _pid: True)
    try:
        assert lock.acquire() is True
    finally:
        lock.release()


def test_secret_redacting_filter_masks_bot_token_query_key_and_proxy_creds():
    import logging

    from core.logger import _SecretRedactingFilter

    flt = _SecretRedactingFilter()
    rec = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname="x.py",
        lineno=1,
        msg="POST https://api.telegram.org/bot123456:AAsecretToken_xyz/getMe?api_key=MYKEY via http://user:pass@proxy:8080",
        args=(),
        exc_info=None,
    )
    assert flt.filter(rec) is True
    rendered = rec.getMessage()
    assert "AAsecretToken_xyz" not in rendered
    assert "MYKEY" not in rendered
    assert "user:pass" not in rendered


@pytest.mark.asyncio
async def test_init_db_isolates_preview_backups_from_production_dir(tmp_path: Path, monkeypatch):
    import core.config as core_config
    import core.database as core_db

    prod_backup_dir = tmp_path / "data" / "backups"
    prod_backup_dir.mkdir(parents=True)
    prod_snap = prod_backup_dir / "studio_20260101_000000_aaaaaa.db"
    prod_snap.write_bytes(b"prod-backup")
    preview_db = tmp_path / "data" / "preview.db"
    preview_db.write_bytes(b"SQLite format 3\x00" + b"0" * 100)

    captured: dict[str, object] = {}

    def _fake_backup(*, db_path=None, backup_dir=None, max_backups=7):
        captured["db_path"] = db_path
        captured["backup_dir"] = backup_dir
        return tmp_path / "fake.db"

    import core.backup as core_backup

    monkeypatch.setenv("NAIL_LOCAL_PREVIEW", "1")
    monkeypatch.setattr(core_config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(core_config.settings, "db_path", preview_db)
    monkeypatch.setattr(core_backup, "backup_sqlite_database", _fake_backup)
    monkeypatch.setattr(core_db, "_run_alembic_upgrade", lambda _url: None)
    monkeypatch.setattr(core_config.settings, "initial_masters", [])
    monkeypatch.setattr(core_config.settings, "initial_services", [])

    # Patch async_session_maker to skip seeding queries
    from unittest.mock import AsyncMock, MagicMock

    fake_res = MagicMock()
    fake_res.scalar_one_or_none.return_value = object()
    fake_session = AsyncMock()
    fake_session.execute = AsyncMock(return_value=fake_res)
    fake_cm = AsyncMock()
    fake_cm.__aenter__.return_value = fake_session
    fake_cm.__aexit__.return_value = False
    monkeypatch.setattr(core_db, "async_session_maker", lambda: fake_cm)

    await core_db.init_db()
    assert captured.get("backup_dir") is None or Path(str(captured["backup_dir"])) != prod_backup_dir
    assert captured.get("backup_dir") is not None

