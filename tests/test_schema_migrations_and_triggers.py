import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest
from sqlalchemy import BigInteger, insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_salon_now, settings
from core.database import _run_alembic_upgrade
from core.exceptions import BookingConflictError
from core.models import Booking, BookingMessage, Master, Service, User
from tests.booking_helpers import create_booking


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
    from core.booking_queries import resolve_manual_client_telegram_id
    from tests.booking_helpers import create_booking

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

    from core.booking_service import BookingConflictError
    from core.config import get_salon_now
    from core.database import engine
    from core.schedule_service import block_time_interval
    from tests.booking_helpers import create_booking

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
    from core.config import settings
    from core.slot_service import get_available_slots
    from tests.booking_helpers import create_booking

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
async def test_update_service_uses_booking_lock_against_concurrent_create(tmp_path):
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from core.catalog_service import update_service
    from core.config import get_salon_now
    from core.db_transactions import configure_sqlite_engine
    from core.exceptions import BookingConflictError, DomainError
    from core.models import Base, Master, Service, User
    from tests.booking_helpers import create_booking

    db_file = tmp_path / "srv_lock_race.db"
    eng = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    configure_sqlite_engine(eng.sync_engine)
    sm = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

    try:
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sm() as seed:
            seed.add(User(telegram_id=5568814893, full_name="Admin", role="admin", is_active=True))
            seed.add(Master(full_name="M1", is_active=True))
            seed.add(Service(name="Gel", duration_minutes=60, price=1500, is_active=True))
            await seed.commit()

        target_date = get_salon_now().date() + timedelta(days=5)

        async def _deactivate():
            async with sm() as s1:
                await update_service(s1, service_id=1, is_active=False, admin_telegram_id=5568814893)

        async def _book():
            async with sm() as s2:
                return await create_booking(
                    s2,
                    client_telegram_id=999000101,
                    client_name="Анна",
                    client_phone="+79991112233",
                    master_id=1,
                    service_id=1,
                    booking_date=target_date,
                    start_time=time(15, 0),
                    expected_price=1500.0,
                    expected_duration_minutes=60,
                )

        # Run both concurrently: either booking succeeds before deactivation, or fails cleanly as inactive
        outcomes = await asyncio.gather(_deactivate(), _book(), return_exceptions=True)
        assert not isinstance(outcomes[0], BaseException), f"update_service failed: {outcomes[0]}"
        if isinstance(outcomes[1], BaseException):
            assert isinstance(outcomes[1], (BookingConflictError, DomainError))
            assert "не активна" in str(outcomes[1]).lower()
    finally:
        await eng.dispose()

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
