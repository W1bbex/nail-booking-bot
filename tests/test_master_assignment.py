from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_service import (
    admin_reassign_booking,
    claim_booking_by_master,
    client_accept_any_master,
    create_booking,
    decline_booking_by_master,
    process_expired_bookings,
)
from core.catalog_service import bind_master_by_telegram
from core.config import get_salon_now, settings
from core.models import Master
from core.schedule_service import block_time_interval, get_free_active_masters


@pytest.mark.asyncio
async def test_master_binding_and_order_claim(db_session: AsyncSession):
    res = await db_session.execute(select(Master).where(Master.id == 1))
    m1 = res.scalar_one()
    m1.telegram_username = "@megausername1"
    m1.telegram_id = None
    await db_session.commit()

    bound = await bind_master_by_telegram(db_session, telegram_id=777001, username="megausername1")
    assert bound is not None
    assert bound.id == 1
    assert bound.telegram_id == 777001

    target_date = date.today() + timedelta(days=14)
    booking = await create_booking(
        session=db_session,
        client_telegram_id=999888,
        client_name="Тест Клейм",
        client_phone="+79991112233",
        master_id=0,
        service_id=1,
        booking_date=target_date,
        start_time=time(15, 0),
    )
    assert booking.is_any_master is True

    ok, msg, claimed = await claim_booking_by_master(db_session, booking.id, master_telegram_id=777001)
    assert ok is True
    assert claimed.status == "confirmed"
    assert claimed.master_id == 1

    ok2, msg2, _ = await claim_booking_by_master(db_session, booking.id, master_telegram_id=999999)
    assert ok2 is False
    assert "уже принят" in msg2 or "не зарегистрированы" in msg2


@pytest.mark.asyncio
async def test_master_decline_and_client_reassign_flow(db_session: AsyncSession):
    res = await db_session.execute(select(Master).where(Master.id == 1))
    m1 = res.scalar_one()
    m1.telegram_id = 777001
    await db_session.commit()

    target_date = date.today() + timedelta(days=5)
    booking = await create_booking(
        session=db_session,
        client_telegram_id=888777,
        client_name="Клиент Персональный",
        client_phone="+79998887766",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(16, 0),
    )
    assert booking.is_any_master is False

    ok, flow_status, b_updated = await decline_booking_by_master(db_session, booking.id, master_telegram_id=777001)
    assert ok is True
    assert flow_status == "declined_specific"
    assert b_updated.status == "awaiting_client_choice"
    assert b_updated.client_reassign_deadline is not None
    assert "1" in (b_updated.declined_master_ids or "")

    ok_c, _, reassigned = await client_accept_any_master(db_session, booking.id, client_telegram_id=888777)
    assert ok_c is True
    assert reassigned.status == "pending"
    assert reassigned.is_any_master is True
    assert reassigned.client_reassign_deadline is None


@pytest.mark.asyncio
async def test_watchdog_auto_assigns_expired_pending_booking(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=6)
    booking = await create_booking(
        session=db_session,
        client_telegram_id=666555,
        client_name="Клиент Таймаут",
        client_phone="+79995554433",
        master_id=0,
        service_id=1,
        booking_date=target_date,
        start_time=time(12, 0),
    )
    booking.assignment_deadline = datetime.now() - timedelta(minutes=5)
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
    booking = await create_booking(
        session=db_session,
        client_telegram_id=111222,
        client_name="Клиент К Мастеру 1",
        client_phone="+79993332211",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(14, 0),
    )
    assert booking.is_any_master is False
    assert booking.master_id == 1

    ok, msg, b_res = await claim_booking_by_master(db_session, booking.id, master_telegram_id=888002)
    assert ok is False
    assert "конкретному мастеру" in msg
    assert b_res.master_id == 1


@pytest.mark.asyncio
async def test_admin_reassign_rejects_busy_or_break_master(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=9)
    b1 = await create_booking(
        session=db_session,
        client_telegram_id=555111,
        client_name="Запись 1",
        client_phone="+79991110001",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(12, 0),
    )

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
    booking = await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Клиент Отказ Всех",
        client_phone="+79990001122",
        master_id=0,
        service_id=2,
        booking_date=target_date,
        start_time=time(15, 0),
    )
    first_master_tg = 777001 if booking.master_id == 1 else 777002
    second_master_tg = 777002 if booking.master_id == 1 else 777001

    ok1, status1, _ = await decline_booking_by_master(db_session, booking.id, first_master_tg)
    assert ok1 is True
    assert status1 == "declined_any"

    ok2, status2, _ = await decline_booking_by_master(db_session, booking.id, second_master_tg)
    assert ok2 is True
    assert status2 == "all_declined"


@pytest.mark.asyncio
async def test_any_master_does_not_exclude_its_own_reservation(db_session: AsyncSession, monkeypatch):
    m2 = await db_session.get(Master, 2)
    if m2:
        m2.is_active = False
        await db_session.commit()

    monkeypatch.setattr(settings, "salon", {**settings.salon, "auto_assign_on_timeout": True})
    target_date = get_salon_now().date() + timedelta(days=3)
    booking = await create_booking(
        session=db_session,
        client_telegram_id=441122,
        client_name="Client",
        client_phone="+79990000000",
        master_id=0,
        service_id=1,
        booking_date=target_date,
        start_time=time(12, 0),
    )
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
    booking = await create_booking(
        session=db_session,
        client_telegram_id=441122,
        client_name="Client",
        client_phone="+79990000000",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(12, 0),
    )
    await cancel_booking(db_session, booking.id, 441122)
    accepted, _, updated_booking = await client_accept_any_master(db_session, booking.id, 441122)
    assert (accepted, updated_booking.status) == (False, "cancelled_by_client")
