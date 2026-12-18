from datetime import date, datetime, time, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_assignment_service import (
    admin_reassign_booking,
    claim_booking_by_master,
    client_accept_any_master,
    decline_booking_by_master,
)
from core.booking_expiration_service import process_expired_bookings
from core.booking_service import MasterActionResult, cancel_booking, create_booking
from core.config import get_salon_now, settings
from core.exceptions import BookingConflictError
from core.master_binding_service import (
    bind_master_by_admin_telegram_id,
    bind_master_by_invite_token,
    create_master_bind_invite,
)
from core.models import Master
from core.schedule_service import block_time_interval, get_free_active_masters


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
    from core.booking_service import cancel_booking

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


@pytest.mark.asyncio
async def test_admin_claim_not_registered_does_not_edit_message():
    """Verify unauthorized master claims do not overwrite or erase public broadcast cards."""
    from handlers.master import cb_master_claim

    call = MagicMock()
    call.from_user.id = 12345
    call.data = "master_claim:99"
    call.answer = AsyncMock()
    call.message.edit_text = AsyncMock()

    with patch(
        "core.booking_assignment_service.claim_booking_by_master",
        new_callable=AsyncMock,
    ) as mock_claim:
        mock_claim.return_value = MasterActionResult(
            ok=False,
            message="Вы не зарегистрированы как мастер студии",
            booking=None,
        )
        with patch("handlers.master.get_session") as mock_maker:
            mock_session = AsyncMock()
            mock_maker.return_value.__aenter__.return_value = mock_session

            await cb_master_claim(call)

            call.answer.assert_called_once_with("Вы не зарегистрированы как мастер студии", show_alert=True)
            call.message.edit_text.assert_not_called()


@pytest.mark.asyncio
async def test_pending_reservation_blocks_slot_in_free_masters_search(db_session):
    """Verify that a pending any-master reservation blocks its assigned slot from other queries."""
    target_date = get_salon_now().date() + timedelta(days=4)
    b = (
        await create_booking(
            session=db_session,
            client_telegram_id=888111,
            client_name="Клиент 1",
            client_phone="+79991112233",
            master_id=0,
            service_id=1,
            booking_date=target_date,
            start_time=time(14, 0),
        )
    ).booking
    assert b.master_id == 1
    assert b.status == "pending"

    free = await get_free_active_masters(
        db_session, target_date, time(14, 0), time(15, 0)
    )
    free_ids = [m.id for m in free]
    assert 1 not in free_ids, "Master 1 must be occupied by pending reservation"

    free_self = await get_free_active_masters(
        db_session, target_date, time(14, 0), time(15, 0), exclude_booking_id=b.id
    )
    assert any(m.id == 1 for m in free_self)


@pytest.mark.asyncio
async def test_cannot_decline_cancelled_or_completed_booking(db_session):
    """Verify masters cannot decline already cancelled or completed orders."""
    target_date = get_salon_now().date() + timedelta(days=4)
    b = (
        await create_booking(
            session=db_session,
            client_telegram_id=888112,
            client_name="Клиент 2",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(11, 0),
        )
    ).booking
    await cancel_booking(db_session, b.id, actor_telegram_id=5568814893, is_admin_action=True)
    await db_session.refresh(b)
    assert b.status == "cancelled_by_admin"

    m1 = await db_session.get(Master, 1)
    m1.telegram_id = 777001
    await db_session.commit()

    dec_res = await decline_booking_by_master(db_session, b.id, 777001)
    assert dec_res.ok is False
    assert "Нельзя отклонить заказ в статусе" in dec_res.message
    assert dec_res.booking is not None and dec_res.booking.declined_master_ids is None


@pytest.mark.asyncio
async def test_admin_reassign_booking_rejects_cancelled_or_completed(db_session):
    """Verify administrator cannot reassign already cancelled or completed orders."""
    target_date = get_salon_now().date() + timedelta(days=4)
    b = (
        await create_booking(
            session=db_session,
            client_telegram_id=888113,
            client_name="Клиент 3",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(12, 0),
        )
    ).booking
    await cancel_booking(db_session, b.id, actor_telegram_id=5568814893, is_admin_action=True)

    with pytest.raises(ValueError, match="Невозможно переназначить запись в статусе"):
        await admin_reassign_booking(db_session, b.id, new_master_id=2, admin_telegram_id=5568814893)


@pytest.mark.asyncio
async def test_client_accept_any_master_when_no_other_masters_free(db_session):
    """Verify accepting any master fails gracefully without locking previous master when none are free."""
    all_masters = (await db_session.execute(select(Master))).scalars().all()
    for m in all_masters:
        if m.id != 1:
            m.is_active = False
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=4)
    b = (
        await create_booking(
            session=db_session,
            client_telegram_id=888114,
            client_name="Клиент 4",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(13, 0),
        )
    ).booking
    b.status = "awaiting_client_choice"
    b.declined_master_ids = "1"
    await db_session.commit()

    acc_res = await client_accept_any_master(db_session, b.id, client_telegram_id=888114)
    assert acc_res.ok is False
    assert "нет других свободных мастеров" in acc_res.message
    await db_session.refresh(b)
    assert b.status == "awaiting_client_choice"


@pytest.mark.asyncio
async def test_all_masters_declined_releases_slot(db_session):
    """Verify that when all masters decline an any-master booking, the order is cancelled and slot freed."""
    all_masters = (await db_session.execute(select(Master))).scalars().all()
    for m in all_masters:
        if m.id != 1:
            m.is_active = False
    m1 = await db_session.get(Master, 1)
    m1.telegram_id = 777005
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=4)
    b = (
        await create_booking(
            session=db_session,
            client_telegram_id=888115,
            client_name="Клиент 5",
            client_phone="+79991112233",
            master_id=0,
            service_id=1,
            booking_date=target_date,
            start_time=time(15, 0),
        )
    ).booking
    assert b.master_id == 1

    dec_res = await decline_booking_by_master(db_session, b.id, 777005)
    assert dec_res.ok is True
    assert dec_res.message == "all_declined"
    assert dec_res.booking is not None
    assert dec_res.booking.status == "cancelled_by_admin"
    assert dec_res.booking.assignment_deadline is None

    free = await get_free_active_masters(db_session, target_date, time(15, 0), time(16, 0))
    assert any(m.id == 1 for m in free)


@pytest.mark.asyncio
async def test_expired_pending_booking_cancels_when_no_masters_free(db_session, monkeypatch):
    """Verify expired bookings without auto-assignment are cancelled rather than hanging indefinitely."""
    monkeypatch.setattr(settings, "salon", {**settings.salon, "auto_assign_on_timeout": False})

    target_date = get_salon_now().date() + timedelta(days=4)
    b_pending = (
        await create_booking(
            session=db_session,
            client_telegram_id=888116,
            client_name="Клиент 6",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(16, 0),
        )
    ).booking
    b_pending.assignment_deadline = get_salon_now() - timedelta(minutes=15)
    await db_session.commit()

    processed = await process_expired_bookings(db_session, bot=None)
    assert processed >= 1
    await db_session.refresh(b_pending)
    assert b_pending.status == "cancelled_by_admin"
    assert b_pending.assignment_deadline is None


@pytest.mark.asyncio
async def test_bind_master_by_telegram_duplicate_protection(db_session):
    from core.exceptions import BookingConflictError
    from core.master_binding_service import (
        bind_master_by_admin_telegram_id,
        bind_master_by_invite_token,
        create_master_bind_invite,
    )

    m1 = Master(full_name="Мастер А", specialization="Маникюр", experience_years=2, telegram_username="duplicate_user", is_active=True)
    m2 = Master(full_name="Мастер Б", specialization="Педикюр", experience_years=4, telegram_username="duplicate_user", is_active=True)
    db_session.add_all([m1, m2])
    await db_session.commit()
    m1_id, m2_id = m1.id, m2.id

    invite_1 = await create_master_bind_invite(db_session, m1_id)
    claimed = await bind_master_by_invite_token(db_session, 777666555, invite_1.token)
    assert claimed.telegram_id == 777666555

    with pytest.raises(BookingConflictError):
        await bind_master_by_admin_telegram_id(db_session, m2_id, 777666555)

    invite_2 = await create_master_bind_invite(db_session, m2_id)
    with pytest.raises(BookingConflictError):
        await bind_master_by_invite_token(db_session, 777666555, invite_2.token)


@pytest.mark.asyncio
async def test_decline_broadcast_rejects_already_confirmed_booking_without_mutating_declined_ids(
    db_session,
):
    from core.booking_assignment_service import claim_booking_by_master, decline_booking_by_master
    from core.models import NotificationOutbox

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Клиент Broadcast",
            client_phone="+79991112233",
            master_id=0,
            service_id=1,
            booking_date=target_date,
            start_time=time(11, 0),
            outbox_event_type=None,
        )
    ).booking

    claim_res = await claim_booking_by_master(db_session, booking.id, 301, enqueue_outbox=False)
    assert claim_res.ok

    late_decline = await decline_booking_by_master(db_session, booking.id, 302)
    assert late_decline.ok is False
    assert "уже принят" in late_decline.message.lower()

    await db_session.refresh(booking)
    assert booking.status == "confirmed"
    assert booking.master_id == masters[0].id
    assert booking.declined_master_ids in (None, "")

    outbox_rows = (
        await db_session.execute(
            select(NotificationOutbox).where(
                NotificationOutbox.booking_id == booking.id,
                NotificationOutbox.event_type == "booking_declined",
            )
        )
    ).scalars().all()
    assert outbox_rows == []


@pytest.mark.asyncio
async def test_client_accept_any_master_rejects_past_visit(db_session):
    from core.booking_assignment_service import client_accept_any_master

    target_date = get_salon_now().date() + timedelta(days=2)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Опоздавший",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(12, 0),
            outbox_event_type=None,
        )
    ).booking
    booking.status = "awaiting_client_choice"
    booking.booking_date = get_salon_now().date() - timedelta(days=1)
    booking.start_time = time(10, 0)
    booking.end_time = time(11, 0)
    await db_session.commit()

    res = await client_accept_any_master(db_session, booking.id, 999000101)
    assert res.ok is False
    assert "прошло" in res.message.lower() or "наступило" in res.message.lower()
    await db_session.refresh(booking)
    assert booking.status == "awaiting_client_choice"


@pytest.mark.asyncio
async def test_expired_booking_rollback_does_not_cause_missing_greenlet_on_notifications(
    db_session, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sqlalchemy import event as sa_event
    from sqlalchemy.exc import OperationalError

    from core.booking_expiration_service import process_expired_bookings
    from core.config import settings

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    monkeypatch.setattr(settings, "salon", {**settings.salon, "auto_assign_on_timeout": True})

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=6)
    b1 = (
        await create_booking(
            db_session, 999000101, "First Auto", "+79990001122",
            0, 1, target_date, time(10, 0), outbox_event_type=None,
        )
    ).booking
    b2 = (
        await create_booking(
            db_session, 999000101, "Second Fails", "+79990001123",
            0, 1, target_date, time(13, 0), outbox_event_type=None,
        )
    ).booking
    b1.assignment_deadline = get_salon_now() - timedelta(minutes=10)
    b2.assignment_deadline = get_salon_now() - timedelta(minutes=10)
    await db_session.commit()

    def fail_second_booking_flush(session, _flush_context, _instances):
        for obj in session.dirty:
            if getattr(obj, "id", None) == b2.id and getattr(obj, "status", None) != "pending":
                raise OperationalError("UPDATE bookings", {}, Exception("simulated lock on b2"))

    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=410)),
        edit_message_text=AsyncMock(),
    )
    sa_event.listen(db_session.sync_session, "before_flush", fail_second_booking_flush)
    try:
        processed = await process_expired_bookings(db_session, bot=bot)
    finally:
        sa_event.remove(db_session.sync_session, "before_flush", fail_second_booking_flush)

    assert processed == 1
    assert bot.send_message.await_count >= 2


@pytest.mark.asyncio
async def test_bind_master_by_telegram_handles_concurrent_user_creation(
    db_session, monkeypatch
):
    from core.master_binding_service import bind_master_by_invite_token, create_master_bind_invite
    from core.models import User

    tg_id = 888777666
    m = Master(
        full_name="Мастер Гонка",
        specialization="Маникюр",
        experience_years=3,
        telegram_username="race_master",
        is_active=True,
    )
    peer_user = User(telegram_id=tg_id, full_name="Peer Created", role="client")
    db_session.add_all([m, peer_user])
    await db_session.commit()
    db_session.expunge(peer_user)

    invite = await create_master_bind_invite(db_session, m.id)

    orig_execute = db_session.execute
    missed_once = {"done": False}

    class _EmptyScalarResult:
        def scalar_one_or_none(self):
            return None

    async def execute_with_stale_user_read(stmt, *args, **kwargs):
        if not missed_once["done"] and "FROM users" in str(stmt):
            missed_once["done"] = True
            return _EmptyScalarResult()
        return await orig_execute(stmt, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", execute_with_stale_user_read)
    bound = await bind_master_by_invite_token(db_session, tg_id, invite.token)
    assert bound is not None
    assert bound.telegram_id == tg_id

    user_row = (await db_session.execute(select(User).where(User.telegram_id == tg_id))).scalar_one()
    assert user_row.role == "master"


@pytest.mark.asyncio
async def test_process_expired_bookings_cancels_past_direct_master_pending(db_session: AsyncSession):
    now_m = get_salon_now()
    future_date = now_m.date() + timedelta(days=3)
    direct_pending = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Конкретный Мастер",
            client_phone="+79990001122",
            master_id=1,
            service_id=1,
            booking_date=future_date,
            start_time=time(11, 0),
        )
    ).booking
    assert direct_pending.is_any_master is False
    assert direct_pending.assignment_deadline is None

    direct_pending.booking_date = now_m.date() - timedelta(days=1)
    await db_session.commit()

    processed = await process_expired_bookings(db_session, bot=None)
    assert processed >= 1
    await db_session.refresh(direct_pending)
    assert direct_pending.status == "cancelled_by_admin"


@pytest.mark.asyncio
async def test_claim_booking_by_master_rejects_started_pending_booking(db_session: AsyncSession):
    m1 = await db_session.get(Master, 1)
    m2 = await db_session.get(Master, 2)
    assert m1 is not None and m2 is not None
    m1.telegram_id = 777001
    m2.telegram_id = 777002
    await db_session.commit()

    now_m = get_salon_now()
    future_date = now_m.date() + timedelta(days=3)
    direct = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Конкретный Просрочен",
            client_phone="+79990001123",
            master_id=m1.id,
            service_id=1,
            booking_date=future_date,
            start_time=time(11, 0),
        )
    ).booking
    broadcast = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000102,
            client_name="Любой Просрочен",
            client_phone="+79990001124",
            master_id=0,
            service_id=1,
            booking_date=future_date,
            start_time=time(14, 0),
        )
    ).booking

    past_date = now_m.date() - timedelta(days=1)
    direct.booking_date = past_date
    broadcast.booking_date = past_date
    await db_session.commit()

    res_direct = await claim_booking_by_master(db_session, direct.id, m1.telegram_id)
    assert res_direct.ok is False
    assert res_direct.stale_card is True
    assert "просрочен" in res_direct.message.lower()

    res_broadcast = await claim_booking_by_master(db_session, broadcast.id, m2.telegram_id)
    assert res_broadcast.ok is False
    assert res_broadcast.stale_card is True
    assert "просрочен" in res_broadcast.message.lower()

    await db_session.refresh(direct)
    await db_session.refresh(broadcast)
    assert direct.status == "pending"
    assert broadcast.status == "pending"


@pytest.mark.asyncio
async def test_admin_reassign_rejects_overdue_pending_and_ended_confirmed(
    db_session: AsyncSession,
    monkeypatch,
):
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    now_m = get_salon_now()
    future_date = now_m.date() + timedelta(days=3)
    past_date = now_m.date() - timedelta(days=1)

    b_pending = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000201,
            client_name="Просроченный Pending",
            client_phone="+79990002201",
            master_id=1,
            service_id=1,
            booking_date=future_date,
            start_time=time(11, 0),
        )
    ).booking
    b_awaiting = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000202,
            client_name="Просроченный Awaiting",
            client_phone="+79990002202",
            master_id=1,
            service_id=1,
            booking_date=future_date,
            start_time=time(13, 0),
        )
    ).booking
    b_ended = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000203,
            client_name="Завершённый По Времени",
            client_phone="+79990002203",
            master_id=1,
            service_id=1,
            booking_date=future_date,
            start_time=time(15, 0),
            auto_confirm=True,
        )
    ).booking
    b_ongoing = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000204,
            client_name="Идёт Сейчас",
            client_phone="+79990002204",
            master_id=1,
            service_id=1,
            booking_date=future_date + timedelta(days=1),
            start_time=time(12, 0),
            auto_confirm=True,
        )
    ).booking

    b_pending.booking_date = past_date
    b_awaiting.status = "awaiting_client_choice"
    b_awaiting.booking_date = past_date
    b_ended.booking_date = past_date
    await db_session.commit()
    pending_id, awaiting_id, ended_id, ongoing_id = (
        b_pending.id,
        b_awaiting.id,
        b_ended.id,
        b_ongoing.id,
    )
    mid_visit_now = datetime.combine(b_ongoing.booking_date, b_ongoing.start_time) + timedelta(minutes=1)

    with pytest.raises(ValueError, match="просрочен"):
        await admin_reassign_booking(db_session, pending_id, new_master_id=2, admin_telegram_id=9001)
    with pytest.raises(ValueError, match="просрочен"):
        await admin_reassign_booking(db_session, awaiting_id, new_master_id=2, admin_telegram_id=9001)
    with pytest.raises(ValueError, match="окончания"):
        await admin_reassign_booking(db_session, ended_id, new_master_id=2, admin_telegram_id=9001)

    await db_session.refresh(b_pending)
    await db_session.refresh(b_awaiting)
    await db_session.refresh(b_ended)
    assert b_pending.status == "pending" and b_pending.master_id == 1
    assert b_awaiting.status == "awaiting_client_choice" and b_awaiting.master_id == 1
    assert b_ended.status == "confirmed" and b_ended.master_id == 1

    # Emergency reassignment remains allowed while an already-confirmed visit is in progress
    monkeypatch.setattr("core.booking_assignment_service.get_salon_now", lambda: mid_visit_now)
    reassigned = await admin_reassign_booking(db_session, ongoing_id, new_master_id=2, admin_telegram_id=9001)
    assert reassigned.booking.master_id == 2
    assert reassigned.booking.status == "confirmed"


@pytest.mark.asyncio
async def test_master_cannot_decline_ended_confirmed_or_overdue_pending_booking(
    db_session: AsyncSession, monkeypatch
):
    from core.models import NotificationOutbox

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    future_date = get_salon_now().date() + timedelta(days=4)
    b_confirmed = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000301,
            client_name="Клиент Ended",
            client_phone="+79990003301",
            master_id=masters[0].id,
            service_id=1,
            booking_date=future_date,
            start_time=time(12, 0),
            auto_confirm=True,
            outbox_event_type=None,
        )
    ).booking
    b_pending = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000302,
            client_name="Клиент Pending Overdue",
            client_phone="+79990003302",
            master_id=masters[0].id,
            service_id=1,
            booking_date=future_date,
            start_time=time(15, 0),
            outbox_event_type=None,
        )
    ).booking

    after_ended_now = datetime.combine(b_confirmed.booking_date, b_confirmed.end_time)
    monkeypatch.setattr("core.booking_assignment_service.get_salon_now", lambda: after_ended_now)
    res_ended = await decline_booking_by_master(db_session, b_confirmed.id, 301)
    assert res_ended.ok is False and res_ended.stale_card is True
    assert "окончания" in res_ended.message

    after_pending_start = datetime.combine(b_pending.booking_date, b_pending.start_time)
    monkeypatch.setattr("core.booking_assignment_service.get_salon_now", lambda: after_pending_start)
    res_pending = await decline_booking_by_master(db_session, b_pending.id, 301)
    assert res_pending.ok is False and res_pending.stale_card is True
    assert "начала" in res_pending.message

    await db_session.refresh(b_confirmed)
    await db_session.refresh(b_pending)
    assert b_confirmed.status == "confirmed"
    assert b_confirmed.confirmed_at is not None
    assert b_pending.status == "pending"
    assert not b_confirmed.declined_master_ids
    assert not b_pending.declined_master_ids
    outbox_rows = list((await db_session.execute(select(NotificationOutbox))).scalars().all())
    assert outbox_rows == []


@pytest.mark.asyncio
async def test_client_reassign_booking_updates_in_place_and_validates_constraints(
    db_session: AsyncSession, monkeypatch
):
    from core.booking_assignment_service import client_reassign_booking
    from core.exceptions import BookingConflictError, DomainPermissionError
    from core.models import Booking

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    master_1_id, master_2_id = masters[0].id, masters[1].id
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    created = await create_booking(
        session=db_session,
        client_telegram_id=999000401,
        client_name="Мария",
        client_phone="+79990004401",
        master_id=master_1_id,
        service_id=1,
        booking_date=target_date,
        start_time=time(14, 0),
        comment="Френч",
    )
    booking_id = created.booking.id
    declined = await decline_booking_by_master(db_session, booking_id, 301)
    assert declined.ok is True and declined.booking is not None
    assert declined.booking.status == "awaiting_client_choice"

    with pytest.raises(DomainPermissionError):
        await client_reassign_booking(
            db_session,
            booking_id,
            client_telegram_id=999000999,
            master_id=master_2_id,
            service_id=1,
            booking_date=target_date,
            start_time=time(14, 0),
            client_name="Чужой",
            client_phone="+79990009999",
        )

    with pytest.raises(BookingConflictError, match="отказался"):
        await client_reassign_booking(
            db_session,
            booking_id,
            client_telegram_id=999000401,
            master_id=master_1_id,
            service_id=1,
            booking_date=target_date,
            start_time=time(14, 0),
            client_name="Мария",
            client_phone="+79990004401",
        )

    # Choosing another master at the SAME slot updates the same booking row in-place
    reassigned = await client_reassign_booking(
        db_session,
        booking_id,
        client_telegram_id=999000401,
        master_id=master_2_id,
        service_id=1,
        booking_date=target_date,
        start_time=time(14, 0),
        client_name="Мария",
        client_phone="+79990004401",
        comment="Другой мастер",
    )
    assert reassigned.booking.id == booking_id
    assert reassigned.booking.status == "pending"
    assert reassigned.booking.master_id == master_2_id
    assert reassigned.booking.client_reassign_deadline is None
    assert reassigned.outbox_id is not None

    all_client_bookings = list((await db_session.execute(select(Booking))).scalars().all())
    assert len(all_client_bookings) == 1

    # Expired client_reassign_deadline blocks reassign
    b = reassigned.booking
    b.status = "awaiting_client_choice"
    b.client_reassign_deadline = get_salon_now() - timedelta(minutes=1)
    await db_session.commit()
    with pytest.raises(ValueError, match="истекло"):
        await client_reassign_booking(
            db_session,
            booking_id,
            client_telegram_id=999000401,
            master_id=master_2_id,
            service_id=1,
            booking_date=target_date,
            start_time=time(16, 0),
            client_name="Мария",
            client_phone="+79990004401",
        )


@pytest.mark.asyncio
async def test_master_cannot_decline_started_confirmed_any_master_booking_while_admin_can_reassign(
    db_session: AsyncSession, monkeypatch
):
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    monkeypatch.setattr(
        "core.booking_service.get_salon_now",
        lambda: datetime.combine(target_date, time(8, 0)),
    )
    monkeypatch.setattr(
        "core.slot_service.get_salon_now",
        lambda: datetime.combine(target_date, time(8, 0)),
    )
    created = await create_booking(
        session=db_session,
        client_telegram_id=999000405,
        client_name="Ольга",
        client_phone="+79990004405",
        master_id=0,
        service_id=1,
        booking_date=target_date,
        start_time=time(10, 0),
        auto_confirm=True,
        outbox_event_type=None,
    )
    booking = created.booking
    assert booking.status == "confirmed"
    assert booking.is_any_master is True

    # 1 minute after visit start (before end_time): master cannot self-decline
    mid_visit_now = datetime.combine(booking.booking_date, booking.start_time) + timedelta(minutes=1)
    monkeypatch.setattr("core.booking_assignment_service.get_salon_now", lambda: mid_visit_now)
    res_decline = await decline_booking_by_master(db_session, booking.id, 301)
    assert res_decline.ok is False and res_decline.stale_card is True
    assert "начавшегося" in res_decline.message

    await db_session.refresh(booking)
    assert booking.status == "confirmed"
    assert booking.master_id == masters[0].id

    # Admin emergency reassignment to another free master still succeeds
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    reassigned = await admin_reassign_booking(db_session, booking.id, masters[1].id, admin_telegram_id=9001)
    assert reassigned.booking.status == "confirmed"
    assert reassigned.booking.master_id == masters[1].id


@pytest.mark.asyncio
async def test_repeat_broadcast_decline_is_idempotent_without_extra_outbox(db_session: AsyncSession):
    from core.models import NotificationOutbox

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    created = await create_booking(
        session=db_session,
        client_telegram_id=999000777,
        client_name="Алиса",
        client_phone="+79990007788",
        master_id=0,
        service_id=1,
        booking_date=get_salon_now().date() + timedelta(days=5),
        start_time=time(13, 0),
        outbox_event_type=None,
    )
    first_decline = await decline_booking_by_master(db_session, created.booking.id, 302)
    assert first_decline.ok is True and first_decline.changed is True and first_decline.outbox_id is not None

    second_decline = await decline_booking_by_master(db_session, created.booking.id, 302)
    assert second_decline.ok is True and second_decline.changed is False and second_decline.outbox_id is None

    outbox_rows = list(
        (
            await db_session.execute(
                select(NotificationOutbox).where(
                    NotificationOutbox.booking_id == created.booking.id,
                    NotificationOutbox.event_type == "booking_declined",
                )
            )
        ).scalars().all()
    )
    assert len(outbox_rows) == 1


@pytest.mark.asyncio
async def test_expiration_reads_fresh_clock_after_acquiring_booking_lock(
    db_session: AsyncSession, monkeypatch
):
    import asyncio

    from core.booking_expiration_service import process_expired_bookings
    from core.booking_lock import booking_lock

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    # Create any_master booking starting at 11:00 with already-expired deadline
    created = await create_booking(
        db_session,
        999000701,
        "Ирина",
        "+79990007701",
        0,
        1,
        target_date,
        time(11, 0),
        outbox_event_type=None,
    )
    b = created.booking
    b.assignment_deadline = datetime.combine(target_date, time(10, 55))
    await db_session.commit()

    # Clock reads 10:59 before lock, but advances to 11:00:02 while waiting for booking_lock
    cur_clock = datetime.combine(target_date, time(10, 59, 0))
    monkeypatch.setattr("core.booking_expiration_service.get_salon_now", lambda: cur_clock)

    await booking_lock.acquire()
    watchdog_task = asyncio.create_task(process_expired_bookings(db_session, None))
    await asyncio.sleep(0)
    cur_clock = datetime.combine(target_date, time(11, 0, 2))
    booking_lock.release()

    processed = await watchdog_task
    assert processed == 1
    await db_session.refresh(b)
    assert b.status == "cancelled_by_admin"


@pytest.mark.asyncio
async def test_client_accept_any_master_and_slots_api_enforce_reassign_deadline(
    client, db_session: AsyncSession, monkeypatch
):
    from core.booking_assignment_service import client_accept_any_master, decline_booking_by_master

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=6)
    created = await create_booking(
        db_session,
        999000101,
        "Ксюша",
        "+79990001199",
        masters[0].id,
        1,
        target_date,
        time(14, 0),
        outbox_event_type=None,
    )
    b = created.booking
    await decline_booking_by_master(db_session, b.id, 301, enqueue_outbox=False)

    # Expire client_reassign_deadline (visit is still in future)
    b.client_reassign_deadline = get_salon_now() - timedelta(seconds=1)
    await db_session.commit()

    res_any = await client_accept_any_master(db_session, b.id, 999000101, enqueue_outbox=False)
    assert res_any.ok is False and res_any.stale_card is True
    assert "истекло" in res_any.message.lower()

    res_slots = await client.get(
        "/api/slots",
        params={
            "master_id": masters[1].id,
            "service_id": 1,
            "date": target_date.isoformat(),
            "reassign_booking_id": b.id,
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_slots.status_code == 400
    assert "истекло" in res_slots.json()["detail"].lower()


@pytest.mark.asyncio
async def test_expiration_rechecks_visit_start_after_free_masters_lookup(
    db_session: AsyncSession, monkeypatch
):
    from core import booking_expiration_service
    from core.booking_expiration_service import process_expired_bookings

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    created = await create_booking(
        db_session,
        999000702,
        "Марина",
        "+79990007702",
        0,
        1,
        target_date,
        time(11, 0),
        outbox_event_type=None,
    )
    b = created.booking
    b.assignment_deadline = datetime.combine(target_date, time(10, 55))
    await db_session.commit()

    cur_clock = datetime.combine(target_date, time(10, 59, 59))
    monkeypatch.setattr(booking_expiration_service, "get_salon_now", lambda: cur_clock)
    orig_get_free = booking_expiration_service.get_free_active_masters

    async def _advancing_get_free(*args, **kwargs):
        nonlocal cur_clock
        result = await orig_get_free(*args, **kwargs)
        cur_clock = datetime.combine(target_date, time(11, 0, 1))
        return result

    monkeypatch.setattr(booking_expiration_service, "get_free_active_masters", _advancing_get_free)

    processed = await process_expired_bookings(db_session, None)
    assert processed == 1
    await db_session.refresh(b)
    assert b.status == "cancelled_by_admin"
