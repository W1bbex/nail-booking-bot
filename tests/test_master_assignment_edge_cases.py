from datetime import time, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_expiration_service import process_expired_bookings
from core.booking_reassign_service import admin_reassign_booking, client_accept_any_master
from core.booking_service import MasterActionResult, cancel_booking
from core.config import get_salon_now, settings
from core.exceptions import BookingConflictError
from core.master_actions_service import claim_booking_by_master, decline_booking_by_master
from core.master_binding_service import (
    bind_master_by_admin_telegram_id,
    bind_master_by_invite_token,
    create_master_bind_invite,
)
from core.models import Master
from core.schedule_service import get_free_active_masters
from tests.booking_helpers import create_booking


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
        "core.master_actions_service.claim_booking_by_master",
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
    from core.master_binding_service import (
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
    from core.master_actions_service import claim_booking_by_master, decline_booking_by_master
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
    from core.booking_reassign_service import client_accept_any_master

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
    from notifiers.assignment_notifiers import dispatch_expired_booking_notifications

    sa_event.listen(db_session.sync_session, "before_flush", fail_second_booking_flush)
    try:
        processed = await process_expired_bookings(
            db_session,
            bot=bot,
            notification_dispatcher=dispatch_expired_booking_notifications,
        )
    finally:
        sa_event.remove(db_session.sync_session, "before_flush", fail_second_booking_flush)

    assert processed == 1
    assert bot.send_message.await_count >= 2

@pytest.mark.asyncio
async def test_bind_master_by_telegram_handles_concurrent_user_creation(
    db_session, monkeypatch
):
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
async def test_decline_specific_master_caps_reassign_deadline_at_visit_start(
    db_session: AsyncSession, monkeypatch
):
    from core import master_actions_service
    from core.models import Booking

    now_m = get_salon_now().replace(second=0, microsecond=0)
    # Schedule visit 5 minutes from now (less than 10-minute client choice window)
    visit_dt = now_m + timedelta(minutes=5)
    m1 = await db_session.get(Master, 1)
    assert m1 is not None
    m1.telegram_id = 777001
    booking = Booking(
        client_user_id=1,
        master_id=1,
        service_id=1,
        booking_date=visit_dt.date(),
        start_time=visit_dt.time(),
        end_time=(visit_dt + timedelta(hours=1)).time(),
        status="pending",
        is_any_master=False,
        client_name="Short Lead",
        client_phone="+79990001122",
    )
    db_session.add(booking)
    await db_session.commit()

    monkeypatch.setattr(master_actions_service, "get_salon_now", lambda: now_m)
    res = await master_actions_service.decline_booking_by_master(
        db_session, booking.id, m1.telegram_id
    )
    assert res.ok is True
    await db_session.refresh(booking)
    assert booking.status == "awaiting_client_choice"
    assert booking.client_reassign_deadline is not None
    assert booking.client_reassign_deadline <= visit_dt

