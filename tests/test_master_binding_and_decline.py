from datetime import datetime, time, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_assignment_service import (
    admin_reassign_booking,
    client_accept_any_master,
    decline_booking_by_master,
)
from core.booking_expiration_service import process_expired_bookings
from core.booking_service import create_booking
from core.config import get_salon_now, settings
from core.exceptions import BookingConflictError
from core.models import Master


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
    from core.exceptions import DomainPermissionError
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
    from core.booking_assignment_service import decline_booking_by_master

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
