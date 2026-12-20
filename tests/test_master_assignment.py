from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_expiration_service import process_expired_bookings
from core.booking_reassign_service import admin_reassign_booking, client_accept_any_master
from core.booking_service import cancel_booking
from core.config import get_salon_now, settings
from core.exceptions import BookingConflictError
from core.master_actions_service import claim_booking_by_master, decline_booking_by_master
from core.master_binding_service import (
    bind_master_by_admin_telegram_id,
    bind_master_by_invite_token,
    create_master_bind_invite,
)
from core.models import Master
from core.schedule_service import block_time_interval, get_free_active_masters
from tests.booking_helpers import create_booking


@pytest.mark.asyncio
async def test_master_binding_and_order_claim(db_session: AsyncSession):
    res = await db_session.execute(select(Master).where(Master.id == 1))
    m1 = res.scalar_one()
    m1.telegram_username = "@megausername1"
    m1.telegram_id = None
    await db_session.commit()

    invite = await create_master_bind_invite(db_session, m1.id)
    bound = await bind_master_by_invite_token(db_session, telegram_id=777001, raw_token=invite.token)
    assert bound is not None
    assert bound.id == 1
    assert bound.telegram_id == 777001

    target_date = date.today() + timedelta(days=14)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999888,
            client_name="Тест Клейм",
            client_phone="+79991112233",
            master_id=0,
            service_id=1,
            booking_date=target_date,
            start_time=time(15, 0),
        )
    ).booking
    assert booking.is_any_master is True

    claim_res = await claim_booking_by_master(db_session, booking.id, master_telegram_id=777001)
    assert claim_res.ok is True
    assert claim_res.booking is not None
    assert claim_res.booking.status == "confirmed"
    assert claim_res.booking.master_id == 1

    claim_res2 = await claim_booking_by_master(db_session, booking.id, master_telegram_id=999999)
    assert claim_res2.ok is False
    assert "уже принят" in claim_res2.message or "не зарегистрированы" in claim_res2.message

@pytest.mark.asyncio
async def test_master_decline_and_client_reassign_flow(db_session: AsyncSession):
    res = await db_session.execute(select(Master).where(Master.id == 1))
    m1 = res.scalar_one()
    m1.telegram_id = 777001
    await db_session.commit()

    target_date = date.today() + timedelta(days=5)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=888777,
            client_name="Клиент Персональный",
            client_phone="+79998887766",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(16, 0),
        )
    ).booking
    assert booking.is_any_master is False

    dec_res = await decline_booking_by_master(db_session, booking.id, master_telegram_id=777001)
    assert dec_res.ok is True
    assert dec_res.message == "declined_specific"
    assert dec_res.booking is not None
    assert dec_res.booking.status == "awaiting_client_choice"
    assert dec_res.booking.client_reassign_deadline is not None
    assert "1" in (dec_res.booking.declined_master_ids or "")

    acc_res = await client_accept_any_master(db_session, booking.id, client_telegram_id=888777)
    assert acc_res.ok is True
    assert acc_res.booking is not None
    assert acc_res.booking.status == "pending"
    assert acc_res.booking.is_any_master is True
    assert acc_res.booking.client_reassign_deadline is None

@pytest.mark.asyncio
async def test_watchdog_auto_assigns_expired_pending_booking(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=6)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=666555,
            client_name="Клиент Таймаут",
            client_phone="+79995554433",
            master_id=0,
            service_id=1,
            booking_date=target_date,
            start_time=time(12, 0),
        )
    ).booking
    booking.assignment_deadline = get_salon_now() - timedelta(minutes=5)
    await db_session.commit()

    processed = await process_expired_bookings(db_session, bot=None)
    assert processed >= 1

    await db_session.refresh(booking)
    assert booking.status == "confirmed"
    assert booking.assignment_deadline is None

@pytest.mark.asyncio
async def test_cannot_claim_booking_assigned_to_specific_master(db_session: AsyncSession):
    res = await db_session.execute(select(Master).where(Master.id == 2))
    m2 = res.scalar_one_or_none()
    if not m2:
        m2 = Master(id=2, full_name="Мастер Два", is_active=True, telegram_id=888002)
        db_session.add(m2)
    else:
        m2.telegram_id = 888002
        m2.is_active = True
        m2.archived_at = None
    await db_session.commit()

    target_date = date.today() + timedelta(days=7)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=111222,
            client_name="Клиент К Мастеру 1",
            client_phone="+79993332211",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(14, 0),
        )
    ).booking
    assert booking.is_any_master is False
    assert booking.master_id == 1

    claim_res = await claim_booking_by_master(db_session, booking.id, master_telegram_id=888002)
    assert claim_res.ok is False
    assert "конкретному мастеру" in claim_res.message
    assert claim_res.booking is not None and claim_res.booking.master_id == 1

@pytest.mark.asyncio
async def test_admin_reassign_rejects_busy_or_break_master(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=9)
    b1 = (
        await create_booking(
            session=db_session,
            client_telegram_id=555111,
            client_name="Запись 1",
            client_phone="+79991110001",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(12, 0),
        )
    ).booking

    await block_time_interval(
        session=db_session,
        master_id=2,
        block_date=target_date,
        start_time=time(12, 0),
        end_time=time(13, 0),
        reason="Обед",
        admin_telegram_id=5568814893,
    )

    with pytest.raises(ValueError, match="имеет перерыв"):
        await admin_reassign_booking(
            session=db_session,
            booking_id=b1.id,
            new_master_id=2,
            admin_telegram_id=5568814893,
        )

@pytest.mark.asyncio
async def test_decline_any_master_returns_all_declined_when_no_masters_left(db_session: AsyncSession):
    m1 = await db_session.get(Master, 1)
    m2 = await db_session.get(Master, 2)
    m1.telegram_id = 777001
    m2.telegram_id = 777002
    await db_session.commit()

    target_date = date.today() + timedelta(days=4)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Клиент Отказ Всех",
            client_phone="+79990001122",
            master_id=0,
            service_id=2,
            booking_date=target_date,
            start_time=time(15, 0),
        )
    ).booking
    first_master_tg = 777001 if booking.master_id == 1 else 777002
    second_master_tg = 777002 if booking.master_id == 1 else 777001

    dec1 = await decline_booking_by_master(db_session, booking.id, first_master_tg)
    assert dec1.ok is True
    assert dec1.message == "declined_any"

    dec2 = await decline_booking_by_master(db_session, booking.id, second_master_tg)
    assert dec2.ok is True
    assert dec2.message == "all_declined"

@pytest.mark.asyncio
async def test_any_master_does_not_exclude_its_own_reservation(db_session: AsyncSession, monkeypatch):
    m2 = await db_session.get(Master, 2)
    if m2:
        m2.is_active = False
        await db_session.commit()

    monkeypatch.setattr(settings, "salon", {**settings.salon, "auto_assign_on_timeout": True})
    target_date = get_salon_now().date() + timedelta(days=3)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=441122,
            client_name="Client",
            client_phone="+79990000000",
            master_id=0,
            service_id=1,
            booking_date=target_date,
            start_time=time(12, 0),
        )
    ).booking
    free = await get_free_active_masters(
        db_session, booking.booking_date, booking.start_time, booking.end_time, exclude_booking_id=booking.id
    )
    recipients = [master.id for master in free]
    booking.assignment_deadline = datetime(2000, 1, 1)
    await db_session.commit()
    await process_expired_bookings(db_session, None)
    assert {"recipients": recipients, "status": booking.status} == {"recipients": [1], "status": "confirmed"}

@pytest.mark.asyncio
async def test_stale_client_button_cannot_resurrect_cancelled_booking(db_session: AsyncSession):

    target_date = get_salon_now().date() + timedelta(days=3)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=441122,
            client_name="Client",
            client_phone="+79990000000",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(12, 0),
        )
    ).booking
    await cancel_booking(db_session, booking.id, 441122)
    acc_res = await client_accept_any_master(db_session, booking.id, 441122)
    assert acc_res.booking is not None
    assert (acc_res.ok, acc_res.booking.status) == (False, "cancelled_by_client")

@pytest.mark.asyncio
async def test_bind_master_by_telegram_prevents_duplicate_telegram_id_across_masters(
    db_session: AsyncSession,
):
    from sqlalchemy.exc import IntegrityError

    from core.catalog_service import delete_master

    m1 = Master(
        full_name="Первый Мастер",
        specialization="Маникюр",
        experience_years=3,
        telegram_username="@first_m",
        is_active=True,
    )
    m2 = Master(
        full_name="Второй Мастер",
        specialization="Педикюр",
        experience_years=4,
        telegram_username="@second_m",
        is_active=True,
    )
    db_session.add_all([m1, m2])
    await db_session.commit()
    m1_id = m1.id
    m2_id = m2.id

    bound_first = await bind_master_by_admin_telegram_id(db_session, m1_id, 555111222)
    assert bound_first is not None and bound_first.id == m1_id

    # Second active master cannot steal or share the same telegram_id
    with pytest.raises(BookingConflictError):
        await bind_master_by_admin_telegram_id(db_session, m2_id, 555111222)
    await db_session.refresh(m2)
    assert m2.telegram_id is None

    # DB partial unique index also rejects direct duplicate active insert
    m3 = Master(
        full_name="Прямая Вставка",
        specialization="Маникюр",
        experience_years=2,
        is_active=True,
        telegram_id=555111222,
    )
    db_session.add(m3)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # After archiving m1, the telegram_id may bind to another active master
    await delete_master(db_session, m1_id)
    rebound = await bind_master_by_admin_telegram_id(db_session, m2_id, 555111222)
    assert rebound is not None and rebound.id == m2_id

def test_master_telegram_id_migration_deduplicates_and_downgrades(tmp_path):
    import sqlite3
    from pathlib import Path

    from alembic.config import Config

    from alembic import command
    from core.database import _run_alembic_upgrade

    db_file = tmp_path / "master_tg_unique.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    root_dir = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(root_dir / "alembic.ini"))
    alembic_cfg.attributes["database_url"] = db_url
    command.upgrade(alembic_cfg, "c4e2d9a71b03")

    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute(
            "INSERT INTO masters(full_name, specialization, experience_years, is_active, telegram_id) "
            "VALUES('Legacy 1', 'S', 1, 1, 888999111)"
        )
        conn.execute(
            "INSERT INTO masters(full_name, specialization, experience_years, is_active, telegram_id) "
            "VALUES('Legacy 2', 'S', 2, 1, 888999111)"
        )
        conn.commit()
    finally:
        conn.close()

    _run_alembic_upgrade(db_url)

    conn = sqlite3.connect(str(db_file))
    try:
        rows = conn.execute("SELECT id, telegram_id FROM masters ORDER BY id").fetchall()
        assert rows == [(1, None), (2, 888999111)]
        idx_names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='masters'"
            ).fetchall()
        }
        assert "uq_masters_active_telegram_id" in idx_names
    finally:
        conn.close()

    command.downgrade(alembic_cfg, "c4e2d9a71b03")
    conn = sqlite3.connect(str(db_file))
    try:
        idx_after = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='masters'"
            ).fetchall()
        }
        assert "uq_masters_active_telegram_id" not in idx_after
    finally:
        conn.close()

@pytest.mark.asyncio
async def test_declined_master_cannot_reclaim_broadcast_booking(db_session: AsyncSession):
    m1 = await db_session.get(Master, 1)
    m2 = await db_session.get(Master, 2)
    assert m1 is not None and m2 is not None
    m1.telegram_id = 777101
    m2.telegram_id = 777102
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=3)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Ольга",
            client_phone="+79991112233",
            master_id=0,
            service_id=1,
            booking_date=target_date,
            start_time=time(13, 0),
        )
    ).booking

    # Assigned master m1 declines the broadcast booking
    dec_res = await decline_booking_by_master(db_session, booking.id, 777101)
    assert dec_res.ok is True

    # Declined master m1 cannot reclaim it via stale callback
    reclaim_res = await claim_booking_by_master(db_session, booking.id, 777101)
    assert reclaim_res.ok is False
    assert "отказались" in reclaim_res.message.lower()
    assert reclaim_res.booking is not None and reclaim_res.booking.status == "pending"

    # Another free active master can still claim it cleanly
    claim_res = await claim_booking_by_master(db_session, booking.id, 777102)
    assert claim_res.ok is True
    assert claim_res.booking is not None
    assert claim_res.booking.status == "confirmed"
    assert claim_res.booking.master_id == m2.id

@pytest.mark.asyncio
async def test_auto_assign_cancels_instead_of_confirming_after_visit_start(
    db_session: AsyncSession, monkeypatch
):
    booking_day = date.today() + timedelta(days=1)
    created_now = datetime.combine(booking_day, time(10, 0))
    monkeypatch.setattr("core.booking_service.get_salon_now", lambda: created_now)
    monkeypatch.setattr(
        settings,
        "salon",
        {**settings.salon, "timeout_today_minutes": 60, "auto_assign_on_timeout": True},
    )

    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Алина",
            client_phone="+79991112233",
            master_id=0,
            service_id=1,
            booking_date=booking_day,
            start_time=time(10, 30),
        )
    ).booking
    assert booking.assignment_deadline == datetime.combine(booking_day, time(10, 30))

    # Even if watchdog wakes up after visit start (e.g. downtime), it must cancel rather than confirm
    after_start = datetime.combine(booking_day, time(10, 45))
    monkeypatch.setattr("core.booking_expiration_service.get_salon_now", lambda: after_start)
    processed = await process_expired_bookings(db_session, None)
    assert processed == 1

    await db_session.refresh(booking)
    assert booking.status == "cancelled_by_admin"
    assert booking.assignment_deadline is None

@pytest.mark.asyncio
async def test_process_expired_bookings_survives_rollback_and_processes_remaining(
    db_session: AsyncSession, monkeypatch
):
    from sqlalchemy.exc import SQLAlchemyError

    booking_day = date.today() + timedelta(days=3)
    b1 = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Клиент 1",
            client_phone="+79991112233",
            master_id=0,
            service_id=1,
            booking_date=booking_day,
            start_time=time(11, 0),
        )
    ).booking
    b2 = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000102,
            client_name="Клиент 2",
            client_phone="+79991112244",
            master_id=0,
            service_id=1,
            booking_date=booking_day,
            start_time=time(14, 0),
        )
    ).booking
    past_deadline = datetime(2000, 1, 1)
    b1.assignment_deadline = past_deadline
    b2.assignment_deadline = past_deadline
    await db_session.commit()

    monkeypatch.setattr(settings, "salon", {**settings.salon, "auto_assign_on_timeout": True})

    orig_commit = db_session.commit
    fail_once = True

    async def flaky_commit():
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise SQLAlchemyError("Simulated commit failure on first booking")
        return await orig_commit()

    monkeypatch.setattr(db_session, "commit", flaky_commit)

    processed = await process_expired_bookings(db_session, None)
    assert processed == 1

    await db_session.refresh(b1)
    await db_session.refresh(b2)
    assert b1.status == "pending"
    assert b2.status == "confirmed"
