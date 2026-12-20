from datetime import date, datetime, time, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_expiration_service import process_expired_bookings
from core.booking_reassign_service import (
    admin_reassign_booking,
    client_accept_any_master,
    client_reassign_booking_from_request,
)
from core.booking_service import (
    BookingMutationResult,
    BookingOptions,
    BookingRequest,
    cancel_booking,
    complete_booking,
    confirm_booking,
    create_booking_from_request,
)
from core.config import get_salon_now
from core.master_actions_service import claim_booking_by_master, decline_booking_by_master
from core.models import Booking, Master
from tests.booking_helpers import create_booking


@pytest.mark.asyncio
async def test_booking_creation_and_status_flow(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=2)

    # 1. Create booking
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Дарья",
            client_phone="+79991112233",
            master_id=1,
            service_id=3,  # 60 min
            booking_date=target_date,
            start_time=time(11, 0),
            comment="Снятие чужого покрытия",
        )
    ).booking

    assert booking.id is not None
    assert booking.status == "pending"
    assert booking.start_time == time(11, 0)
    assert booking.end_time == time(12, 0)
    assert booking.client_name == "Дарья"

    # 2. Admin confirms booking
    confirmed_b = (
        await confirm_booking(
            session=db_session,
            booking_id=booking.id,
            admin_telegram_id=999000199,
        )
    ).booking
    assert confirmed_b.status == "confirmed"
    assert confirmed_b.confirmed_at is not None

    # 3. Client cancels booking
    cancelled_b = (
        await cancel_booking(
            session=db_session,
            booking_id=booking.id,
            actor_telegram_id=999000101,
            is_admin_action=False,
        )
    ).booking
    assert cancelled_b.status == "cancelled_by_client"


@pytest.mark.asyncio
async def test_client_cannot_cancel_past_deadline(db_session: AsyncSession, monkeypatch):
    target_date = date.today()
    # Booking starts in 1 hour
    now_fixed = datetime.combine(target_date, time(14, 0))
    monkeypatch.setattr("core.booking_service.get_salon_now", lambda: now_fixed)

    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Дарья",
            client_phone="+79991112233",
            master_id=1,
            service_id=2,  # 30 min
            booking_date=target_date,
            start_time=time(15, 0),  # 1 hour from now, less than 2 hours deadline!
        )
    ).booking

    with pytest.raises(ValueError, match="не позднее чем за 2 ч"):
        await cancel_booking(
            session=db_session,
            booking_id=booking.id,
            actor_telegram_id=999000101,
            is_admin_action=False,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes_before_start", [60, 0])
async def test_admin_cancels_booking_inside_client_deadline(db_session: AsyncSession, monkeypatch, minutes_before_start):
    """The client is denied near the visit; the administrator can still cancel it."""
    target_date = get_salon_now().date()
    monkeypatch.setattr("core.booking_service.get_salon_now", lambda: datetime.combine(target_date, time(14, 0)))
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Дарья",
            client_phone="+79991112233",
            master_id=1,
            service_id=2,
            booking_date=target_date,
            start_time=time(15, 0),
        )
    ).booking

    booking_id = booking.id
    cancellation_time = datetime.combine(target_date, time(15, 0)) - timedelta(minutes=minutes_before_start)
    monkeypatch.setattr("core.booking_service.get_salon_now", lambda: cancellation_time)
    with pytest.raises(ValueError, match="не позднее чем за 2 ч"):
        await cancel_booking(
            session=db_session, booking_id=booking_id,
            actor_telegram_id=999000101, is_admin_action=False,
        )
    await db_session.refresh(booking)
    assert booking.status == "pending"

    cancelled = (
        await cancel_booking(
            session=db_session,
            booking_id=booking_id,
            actor_telegram_id=999000199,
            is_admin_action=True,
        )
    ).booking
    assert cancelled.status == "cancelled_by_admin"


@pytest.mark.asyncio
async def test_midnight_wrap_and_out_of_bounds_booking_rejected(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=2)

    # Attempt booking that ends past salon closing (21:00)
    with pytest.raises(ValueError, match="выходит за рамки рабочего графика"):
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Дарья",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,  # 90 min
            booking_date=target_date,
            start_time=time(20, 0),  # 20:00 + 90m = 21:30 (exceeds 21:00!)
        )

    # Attempt booking at or after closing time (e.g. 21:00 or 22:00)
    with pytest.raises(ValueError, match="выходит за рамки рабочего графика"):
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Дарья",
            client_phone="+79991112233",
            master_id=1,
            service_id=2,  # 30 min
            booking_date=target_date,
            start_time=time(21, 30),
        )


@pytest.mark.asyncio
async def test_confirm_and_cancel_preserves_relationships_without_missing_greenlet(
    db_session: AsyncSession,
):
    target_date = date.today() + timedelta(days=2)

    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Дарья",
            client_phone="+79991112233",
            master_id=1,
            service_id=2,
            booking_date=target_date,
            start_time=time(12, 0),
        )
    ).booking

    confirmed = (
        await confirm_booking(
            session=db_session,
            booking_id=booking.id,
            admin_telegram_id=5568814893,
        )
    ).booking
    assert confirmed.status == "confirmed"
    assert confirmed.client_user.telegram_id == 999000101
    assert confirmed.master.full_name == "Анна Смирнова"
    assert confirmed.service.duration_minutes == 30

    cancelled = (
        await cancel_booking(
            session=db_session,
            booking_id=booking.id,
            actor_telegram_id=5568814893,
            is_admin_action=True,
        )
    ).booking
    assert cancelled.status == "cancelled_by_admin"
    assert cancelled.client_user.full_name == "Дарья"


@pytest.mark.asyncio
async def test_admin_profile_not_overwritten_by_manual_booking(db_session: AsyncSession):
    from sqlalchemy import select

    from core.models import User

    admin_id = 5568814893
    res = await db_session.execute(select(User).where(User.telegram_id == admin_id))
    admin_user = res.scalar_one_or_none()
    if not admin_user:
        admin_user = User(
            telegram_id=admin_id,
            full_name="Владелец Студии",
            phone="+79990001122",
            role="admin",
        )
        db_session.add(admin_user)
        await db_session.commit()
    else:
        admin_user.full_name = "Владелец Студии"
        admin_user.phone = "+79990001122"
        admin_user.role = "admin"
        await db_session.commit()

    target_date = date.today() + timedelta(days=5)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=admin_id,
            client_name="Елена Клиентка",
            client_phone="+79998887766",
            master_id=1,
            service_id=2,
            booking_date=target_date,
            start_time=time(14, 0),
            comment="Ручная запись",
        )
    ).booking
    assert booking.id is not None

    await db_session.refresh(admin_user)
    assert admin_user.full_name == "Владелец Студии"
    assert admin_user.phone == "+79990001122"
    assert admin_user.role == "admin"


@pytest.mark.asyncio
async def test_cannot_decline_or_cancel_completed_booking(db_session: AsyncSession, monkeypatch):
    from sqlalchemy import select

    from core.models import Master

    target_date = date.today() + timedelta(days=8)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=444333,
            client_name="Клиент Завершённый",
            client_phone="+79997776655",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(11, 0),
        )
    ).booking
    with monkeypatch.context() as mp:
        mp.setattr("core.booking_service.get_salon_now", lambda: datetime.combine(target_date, time(11, 30)))
        booking = (await complete_booking(db_session, booking.id, admin_telegram_id=5568814893)).booking
    assert booking.status == "completed"

    res_m = await db_session.execute(select(Master).where(Master.id == 1))
    m1 = res_m.scalar_one()
    m1.telegram_id = 777001
    await db_session.commit()

    decline_res = await decline_booking_by_master(db_session, booking.id, master_telegram_id=777001)
    assert decline_res.ok is False
    assert "completed" in decline_res.message

    with pytest.raises(ValueError, match="Нельзя отменить уже завершённый визит"):
        await cancel_booking(db_session, booking.id, actor_telegram_id=5568814893, is_admin_action=True)


@pytest.mark.asyncio
async def test_create_booking_min_lead_time_enforcement(db_session: AsyncSession, monkeypatch):
    """Verify create_booking enforces min_lead_minutes for clients but allows override for admins."""
    target_date = date.today()
    now_fixed = datetime.combine(target_date, time(12, 10))
    monkeypatch.setattr("core.booking_service.get_salon_now", lambda: now_fixed)

    with pytest.raises(ValueError, match="минимум за 30 минут"):
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Клиент Спешит",
            client_phone="+79991112233",
            master_id=1,
            service_id=2,  # 30 min
            booking_date=target_date,
            start_time=time(12, 30),
            ignore_lead_time=False,
        )

    admin_booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Клиент С Порога",
            client_phone="+79991112233",
            master_id=1,
            service_id=2,  # 30 min
            booking_date=target_date,
            start_time=time(12, 30),
            ignore_lead_time=True,
        )
    ).booking
    assert admin_booking.id is not None
    assert admin_booking.start_time == time(12, 30)


@pytest.mark.asyncio
async def test_any_master_walk_in_respects_ignore_lead_time(db_session: AsyncSession, monkeypatch):
    target_date = date.today()
    now_fixed = datetime.combine(target_date, time(12, 10))
    monkeypatch.setattr("core.booking_service.get_salon_now", lambda: now_fixed)

    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Экспресс Любой Мастер",
            client_phone="+79991112233",
            master_id=0,
            service_id=2,
            booking_date=target_date,
            start_time=time(12, 30),
            ignore_lead_time=True,
        )
    ).booking
    assert booking.id is not None
    assert booking.is_any_master is True
    assert booking.master_id in (1, 2)


@pytest.mark.asyncio
async def test_manual_booking_isolates_virtual_profiles_by_formatted_phone(db_session: AsyncSession):
    from sqlalchemy import select

    from core.booking_queries import resolve_manual_client_telegram_id
    from core.models import User

    target_date = get_salon_now().date() + timedelta(days=3)

    # 1. Real Telegram client records an unverified phone via online booking
    real_booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=888777666,
            client_name="Алина Формат",
            client_phone="+7 (999) 123-45-67",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(10, 0),
        )
    ).booking
    assert real_booking.client_phone == "+79991234567"

    user_row = (
        await db_session.execute(select(User).where(User.telegram_id == 888777666))
    ).scalar_one()
    assert user_row.phone == "+79991234567"

    # Manual booking lookup must allocate an isolated virtual profile, NOT hijack telegram_id > 0
    resolved = await resolve_manual_client_telegram_id(db_session, "89991234567")
    assert resolved < 0
    assert resolved != 888777666

    manual_booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=resolved,
            client_name="Ручная Клиентка",
            client_phone="+79991234567",
            master_id=1,
            service_id=1,
            booking_date=target_date + timedelta(days=1),
            start_time=time(10, 0),
            comment="Приватный комментарий админа",
            auto_confirm=True,
        )
    ).booking
    assert manual_booking.client_user_id != user_row.id

    with pytest.raises(PermissionError):
        await cancel_booking(db_session, manual_booking.id, actor_telegram_id=888777666)

    # 2. Subsequent manual bookings for the same normalized phone reuse the virtual profile
    reused = await resolve_manual_client_telegram_id(db_session, "+7 (999) 123-45-67")
    assert reused == resolved

    # Legacy formatted virtual profile in DB still resolves without creating duplicates
    legacy_virtual = User(
        telegram_id=-9997654321,
        full_name="Легаси Офлайн Клиент",
        phone="+7 (999) 765-43-21",
        role="client",
    )
    db_session.add(legacy_virtual)
    await db_session.commit()

    legacy_resolved = await resolve_manual_client_telegram_id(db_session, "89997654321")
    assert legacy_resolved == -9997654321


@pytest.mark.asyncio
async def test_cannot_complete_future_booking_or_confirm_past_direct_booking(db_session: AsyncSession):
    from core.exceptions import BookingConflictError

    now_m = get_salon_now()
    future_date = now_m.date() + timedelta(days=2)
    future_booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Будущая Клиентка",
            client_phone="+79990001122",
            master_id=1,
            service_id=1,
            booking_date=future_date,
            start_time=time(14, 0),
            auto_confirm=True,
        )
    ).booking

    with pytest.raises(ValueError, match="раньше времени его начала"):
        await complete_booking(db_session, future_booking.id, admin_telegram_id=5568814893)

    await db_session.refresh(future_booking)
    assert future_booking.status == "confirmed"

    with pytest.raises(BookingConflictError):
        await create_booking(
            session=db_session,
            client_telegram_id=999000202,
            client_name="Вторая Клиентка",
            client_phone="+79990002233",
            master_id=1,
            service_id=1,
            booking_date=future_date,
            start_time=time(14, 0),
        )

    # Past pending direct-master booking (no deadline) cannot be confirmed retroactively
    past_date = now_m.date() - timedelta(days=1)
    stale_pending = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Просроченная Заявка",
            client_phone="+79990001122",
            master_id=1,
            service_id=1,
            booking_date=future_date,
            start_time=time(17, 0),
            outbox_event_type=None,
        )
    ).booking
    stale_pending.booking_date = past_date
    await db_session.commit()

    with pytest.raises(ValueError, match="просроченную запись"):
        await confirm_booking(db_session, stale_pending.id, admin_telegram_id=5568814893)


@pytest.mark.asyncio
async def test_booking_mutations_return_typed_results_without_dynamic_orm_attrs(
    db_session: AsyncSession,
):
    target_date = get_salon_now().date() + timedelta(days=3)

    created = await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Контракт Тест",
        client_phone="+79991112233",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(13, 0),
        idempotency_key="contract-key-1",
        idempotency_hash="contract-hash-1",
    )
    assert isinstance(created, BookingMutationResult)
    assert created.changed is True
    assert created.idempotent_replay is False
    assert isinstance(created.outbox_id, int)

    replayed = await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Контракт Тест",
        client_phone="+79991112233",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(13, 0),
        idempotency_key="contract-key-1",
        idempotency_hash="contract-hash-1",
    )
    assert isinstance(replayed, BookingMutationResult)
    assert replayed.booking.id == created.booking.id
    assert replayed.changed is False
    assert replayed.idempotent_replay is True
    assert replayed.outbox_id is None

    confirmed_first = await confirm_booking(db_session, created.booking.id, 5568814893)
    assert isinstance(confirmed_first, BookingMutationResult)
    assert confirmed_first.changed is True
    assert isinstance(confirmed_first.outbox_id, int)

    confirmed_second = await confirm_booking(db_session, created.booking.id, 5568814893)
    assert isinstance(confirmed_second, BookingMutationResult)
    assert confirmed_second.changed is False
    assert confirmed_second.outbox_id is None

    for attr in ("_outbox_id", "_just_confirmed", "_just_claimed", "_idempotent_replay"):
        assert not hasattr(created.booking, attr)
        assert not hasattr(replayed.booking, attr)
        assert not hasattr(confirmed_first.booking, attr)
        assert not hasattr(confirmed_second.booking, attr)


@pytest.mark.asyncio
async def test_booking_mutations_succeed_without_post_commit_refresh(
    db_session: AsyncSession,
    monkeypatch,
):
    m1 = (await db_session.execute(select(Master).where(Master.id == 1))).scalar_one()
    m2 = (await db_session.execute(select(Master).where(Master.id == 2))).scalar_one()
    m1.telegram_id = 777000111
    m2.telegram_id = 777000222
    await db_session.commit()

    future_date = get_salon_now().date() + timedelta(days=4)
    past_date = get_salon_now().date() - timedelta(days=1)

    past_booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Прошлый Визит",
            client_phone="+79991112233",
            master_id=1,
            service_id=2,
            booking_date=future_date,
            start_time=time(10, 0),
            outbox_event_type=None,
        )
    ).booking
    past_booking.booking_date = past_date
    past_booking.status = "confirmed"
    await db_session.commit()

    refresh_spy = AsyncMock(side_effect=RuntimeError("post-commit refresh must not run"))
    monkeypatch.setattr(db_session, "refresh", refresh_spy)

    # 1. Create booking
    created = await create_booking_from_request(
        db_session,
        BookingRequest(
            client_telegram_id=999000101,
            client_name="Дарья",
            client_phone="+79991112233",
            master_id=1,
            service_id=2,
            booking_date=future_date,
            start_time=time(11, 0),
        ),
        BookingOptions(),
    )
    assert created.booking.id is not None
    assert created.booking.status == "pending"
    assert created.outbox_id is not None

    # 2. Confirm booking
    confirmed = await confirm_booking(db_session, created.booking.id, admin_telegram_id=5568814893)
    assert confirmed.changed is True
    assert confirmed.booking.status == "confirmed"
    assert confirmed.booking.confirmed_at is not None

    # 3. Cancel booking
    to_cancel = await create_booking_from_request(
        db_session,
        BookingRequest(
            client_telegram_id=999000202,
            client_name="Вторая Клиентка",
            client_phone="+79990002233",
            master_id=1,
            service_id=2,
            booking_date=future_date,
            start_time=time(12, 0),
        ),
    )
    cancelled = await cancel_booking(
        db_session,
        to_cancel.booking.id,
        actor_telegram_id=5568814893,
        is_admin_action=True,
    )
    assert cancelled.booking.status == "cancelled_by_admin"

    # 4. Complete past booking
    completed = await complete_booking(db_session, past_booking.id, admin_telegram_id=5568814893)
    assert completed.booking.status == "completed"

    # 5. Any-master claim
    any_booking = (
        await create_booking_from_request(
            db_session,
            BookingRequest(
                client_telegram_id=999000303,
                client_name="Любой Мастер",
                client_phone="+79990003344",
                master_id=0,
                service_id=2,
                booking_date=future_date,
                start_time=time(13, 0),
            ),
        )
    ).booking
    claimed = await claim_booking_by_master(db_session, any_booking.id, master_telegram_id=777000222)
    assert claimed.ok is True
    assert claimed.booking is not None
    assert claimed.booking.status == "confirmed"
    assert claimed.booking.master_id == 2

    # 6. Master decline -> client accept any master
    spec_booking = (
        await create_booking_from_request(
            db_session,
            BookingRequest(
                client_telegram_id=999000404,
                client_name="Отказ Клиент",
                client_phone="+79990004455",
                master_id=1,
                service_id=2,
                booking_date=future_date,
                start_time=time(14, 0),
            ),
        )
    ).booking
    declined = await decline_booking_by_master(db_session, spec_booking.id, master_telegram_id=777000111)
    assert declined.ok is True
    assert declined.booking is not None
    assert declined.booking.status == "awaiting_client_choice"

    accepted_any = await client_accept_any_master(db_session, spec_booking.id, client_telegram_id=999000404)
    assert accepted_any.ok is True
    assert accepted_any.booking is not None
    assert accepted_any.booking.status == "pending"

    # 7. Master decline -> client reassign -> admin reassign
    reassign_booking = (
        await create_booking_from_request(
            db_session,
            BookingRequest(
                client_telegram_id=999000505,
                client_name="Перенос Клиент",
                client_phone="+79990005566",
                master_id=1,
                service_id=2,
                booking_date=future_date,
                start_time=time(15, 0),
            ),
        )
    ).booking
    await decline_booking_by_master(db_session, reassign_booking.id, master_telegram_id=777000111)
    client_reassigned = await client_reassign_booking_from_request(
        db_session,
        reassign_booking.id,
        BookingRequest(
            client_telegram_id=999000505,
            client_name="Перенос Клиент",
            client_phone="+79990005566",
            master_id=2,
            service_id=2,
            booking_date=future_date,
            start_time=time(16, 0),
        ),
    )
    assert client_reassigned.booking.status == "pending"
    assert client_reassigned.booking.master_id == 2

    admin_reassigned = await admin_reassign_booking(
        db_session, reassign_booking.id, new_master_id=1, admin_telegram_id=5568814893
    )
    assert admin_reassigned.booking.status == "confirmed"
    assert admin_reassigned.booking.master_id == 1

    # 8. Expired bookings sweep
    expired_booking = (
        await create_booking_from_request(
            db_session,
            BookingRequest(
                client_telegram_id=999000606,
                client_name="Просрочка",
                client_phone="+79990006677",
                master_id=1,
                service_id=2,
                booking_date=future_date,
                start_time=time(17, 0),
            ),
        )
    ).booking
    expired_booking.assignment_deadline = get_salon_now().replace(tzinfo=None) - timedelta(minutes=5)
    expired_booking.deadline_tz = None
    await db_session.commit()

    processed = await process_expired_bookings(db_session, bot=None)
    assert processed >= 1

    # Verify persisted DB state directly without refresh()
    persisted = {
        row.id: row
        for row in (await db_session.execute(select(Booking))).scalars().all()
    }
    assert persisted[created.booking.id].status == "confirmed"
    assert persisted[to_cancel.booking.id].status == "cancelled_by_admin"
    assert persisted[past_booking.id].status == "completed"
    assert persisted[any_booking.id].status == "confirmed"
    assert persisted[spec_booking.id].status == "pending"
    assert persisted[reassign_booking.id].status == "confirmed"
    assert persisted[reassign_booking.id].master_id == 1
    assert persisted[expired_booking.id].status in ("confirmed", "cancelled_by_admin")
    assert refresh_spy.await_count == 0
