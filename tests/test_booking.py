from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from core.booking_service import (
    cancel_booking,
    complete_booking,
    confirm_booking,
    create_booking,
    decline_booking_by_master,
)
from core.config import get_salon_now


@pytest.mark.asyncio
async def test_booking_creation_and_status_flow(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=2)

    # 1. Create booking
    booking = await create_booking(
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

    assert booking.id is not None
    assert booking.status == "pending"
    assert booking.start_time == time(11, 0)
    assert booking.end_time == time(12, 0)
    assert booking.client_name == "Дарья"

    # 2. Admin confirms booking
    confirmed_b = await confirm_booking(
        session=db_session,
        booking_id=booking.id,
        admin_telegram_id=999000199,
    )
    assert confirmed_b.status == "confirmed"
    assert confirmed_b.confirmed_at is not None

    # 3. Client cancels booking
    cancelled_b = await cancel_booking(
        session=db_session,
        booking_id=booking.id,
        actor_telegram_id=999000101,
        is_admin_action=False,
    )
    assert cancelled_b.status == "cancelled_by_client"


@pytest.mark.asyncio
async def test_client_cannot_cancel_past_deadline(db_session: AsyncSession, monkeypatch):
    target_date = date.today()
    # Booking starts in 1 hour
    now_fixed = datetime.combine(target_date, time(14, 0))
    monkeypatch.setattr("core.booking_service.get_salon_now", lambda: now_fixed)

    booking = await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Дарья",
        client_phone="+79991112233",
        master_id=1,
        service_id=2,  # 30 min
        booking_date=target_date,
        start_time=time(15, 0),  # 1 hour from now, less than 2 hours deadline!
    )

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
    booking = await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Дарья",
        client_phone="+79991112233",
        master_id=1,
        service_id=2,
        booking_date=target_date,
        start_time=time(15, 0),
    )

    cancellation_time = datetime.combine(target_date, time(15, 0)) - timedelta(minutes=minutes_before_start)
    monkeypatch.setattr("core.booking_service.get_salon_now", lambda: cancellation_time)
    with pytest.raises(ValueError, match="не позднее чем за 2 ч"):
        await cancel_booking(
            session=db_session, booking_id=booking.id,
            actor_telegram_id=999000101, is_admin_action=False,
        )
    assert booking.status == "pending"

    cancelled = await cancel_booking(
        session=db_session,
        booking_id=booking.id,
        actor_telegram_id=999000199,
        is_admin_action=True,
    )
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

    booking = await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Дарья",
        client_phone="+79991112233",
        master_id=1,
        service_id=2,
        booking_date=target_date,
        start_time=time(12, 0),
    )

    confirmed = await confirm_booking(
        session=db_session,
        booking_id=booking.id,
        admin_telegram_id=5568814893,
    )
    assert confirmed.status == "confirmed"
    assert confirmed.client_user.telegram_id == 999000101
    assert confirmed.master.full_name == "Анна Смирнова"
    assert confirmed.service.duration_minutes == 30

    cancelled = await cancel_booking(
        session=db_session,
        booking_id=booking.id,
        actor_telegram_id=5568814893,
        is_admin_action=True,
    )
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
    booking = await create_booking(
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
    assert booking.id is not None

    await db_session.refresh(admin_user)
    assert admin_user.full_name == "Владелец Студии"
    assert admin_user.phone == "+79990001122"
    assert admin_user.role == "admin"


@pytest.mark.asyncio
async def test_cannot_decline_or_cancel_completed_booking(db_session: AsyncSession):
    from sqlalchemy import select

    from core.models import Master

    target_date = date.today() + timedelta(days=8)
    booking = await create_booking(
        session=db_session,
        client_telegram_id=444333,
        client_name="Клиент Завершённый",
        client_phone="+79997776655",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(11, 0),
    )
    booking = await complete_booking(db_session, booking.id, admin_telegram_id=5568814893)
    assert booking.status == "completed"

    res_m = await db_session.execute(select(Master).where(Master.id == 1))
    m1 = res_m.scalar_one()
    m1.telegram_id = 777001
    await db_session.commit()

    ok, msg, _ = await decline_booking_by_master(db_session, booking.id, master_telegram_id=777001)
    assert ok is False
    assert "completed" in msg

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

    admin_booking = await create_booking(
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
    assert admin_booking.id is not None
    assert admin_booking.start_time == time(12, 30)


@pytest.mark.asyncio
async def test_any_master_walk_in_respects_ignore_lead_time(db_session: AsyncSession, monkeypatch):
    target_date = date.today()
    now_fixed = datetime.combine(target_date, time(12, 10))
    monkeypatch.setattr("core.booking_service.get_salon_now", lambda: now_fixed)

    booking = await create_booking(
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
    assert booking.id is not None
    assert booking.is_any_master is True
    assert booking.master_id in (1, 2)


@pytest.mark.asyncio
async def test_manual_booking_matches_real_client_with_formatted_phone(db_session: AsyncSession):
    from sqlalchemy import select

    from core.booking_service import resolve_manual_client_telegram_id
    from core.models import User

    target_date = get_salon_now().date() + timedelta(days=3)

    # 1. Online booking normalizes stored client_phone & User.phone
    booking = await create_booking(
        session=db_session,
        client_telegram_id=888777666,
        client_name="Алина Формат",
        client_phone="+7 (999) 123-45-67",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(10, 0),
    )
    assert booking.client_phone == "+79991234567"

    user_row = (
        await db_session.execute(select(User).where(User.telegram_id == 888777666))
    ).scalar_one()
    assert user_row.phone == "+79991234567"

    resolved = await resolve_manual_client_telegram_id(db_session, "89991234567")
    assert resolved == 888777666

    # 2. Legacy formatted User.phone already in DB still resolves without virtual duplicate
    legacy_user = User(
        telegram_id=888777667,
        full_name="Легаси Клиент",
        phone="+7 (999) 765-43-21",
        role="client",
    )
    db_session.add(legacy_user)
    await db_session.commit()

    legacy_resolved = await resolve_manual_client_telegram_id(db_session, "89997654321")
    assert legacy_resolved == 888777667
    all_users = (await db_session.execute(select(User))).scalars().all()
    assert all(u.telegram_id > 0 for u in all_users)
