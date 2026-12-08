import asyncio
import sqlite3
from datetime import date, time, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.booking_service import _is_active_slot_integrity_error, _mask_phone, create_booking
from core.models import Booking


@pytest.mark.asyncio
async def test_concurrent_double_booking_prevention(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=5)
    booking_time = time(16, 0)
    master_id = 1
    service_id = 3  # 60 min duration (16:00 to 17:00)

    results = []
    errors = []

    # Use an independent AsyncSession per concurrent task bound to the same engine
    session_factory = async_sessionmaker(db_session.bind, expire_on_commit=False)

    async def attempt_booking(client_id: int, client_name: str):
        try:
            async with session_factory() as session:
                b = (
                    await create_booking(
                        session=session,
                        client_telegram_id=client_id,
                        client_name=client_name,
                        client_phone=f"+7999000{client_id}",
                        master_id=master_id,
                        service_id=service_id,
                        booking_date=target_date,
                        start_time=booking_time,
                    )
                ).booking
                results.append(b)
        except ValueError as e:
            errors.append(str(e))

    # Run 5 simultaneous booking attempts for the same master and slot
    tasks = [
        attempt_booking(999000200 + i, f"Клиент #{i}")
        for i in range(5)
    ]
    await asyncio.gather(*tasks)

    # Exactly ONE booking must succeed
    assert len(results) == 1, f"Expected exactly 1 successful booking, got {len(results)}"
    # The other 4 attempts must be rejected
    assert len(errors) == 4, f"Expected 4 rejected attempts, got {len(errors)}"

    # All errors must explain that the time is already occupied
    for err in errors:
        assert "уже занято другим клиентом" in err

    # Verify database state has exactly 1 record
    res = await db_session.execute(
        select(Booking).where(
            Booking.master_id == master_id,
            Booking.booking_date == target_date,
            Booking.start_time == booking_time,
        )
    )
    db_bookings = res.scalars().all()
    assert len(db_bookings) == 1
    assert db_bookings[0].id == results[0].id


@pytest.mark.asyncio
async def test_unique_index_rejects_active_slot_and_allows_cancelled_slot(db_session: AsyncSession):
    """Verify DB partial unique index rejects conflicting active slots even if asyncio.Lock is bypassed."""
    await db_session.execute(text("DROP TRIGGER trg_bookings_no_overlap_insert"))
    target_date = date.today() + timedelta(days=6)
    slot_start = time(14, 0)
    slot_end = time(15, 0)

    b1 = Booking(
        client_user_id=1,
        master_id=1,
        service_id=3,
        booking_date=target_date,
        start_time=slot_start,
        end_time=slot_end,
        price=1900.0,
        status="pending",
        client_name="Клиент 1",
        client_phone="+79991112233",
    )
    db_session.add(b1)
    await db_session.commit()
    b1_id = b1.id

    # A direct conflicting insert bypasses the application lock.
    b2 = Booking(
        client_user_id=1,
        master_id=1,
        service_id=3,
        booking_date=target_date,
        start_time=slot_start,
        end_time=slot_end,
        price=1900.0,
        status="confirmed",
        client_name="Клиент 2",
        client_phone="+79994445566",
    )
    db_session.add(b2)
    with pytest.raises(IntegrityError) as failure:
        await db_session.commit()
    assert failure.value.orig.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE
    assert _is_active_slot_integrity_error(failure.value)
    await db_session.rollback()

    # Once first booking is cancelled, the partial index allows re-booking the freed slot
    b1_refreshed = (await db_session.execute(select(Booking).where(Booking.id == b1_id))).scalar_one()
    b1_refreshed.status = "cancelled_by_client"
    await db_session.commit()

    b3 = Booking(
        client_user_id=1,
        master_id=1,
        service_id=3,
        booking_date=target_date,
        start_time=slot_start,
        end_time=slot_end,
        price=1900.0,
        status="pending",
        client_name="Клиент 3",
        client_phone="+79997778899",
    )
    db_session.add(b3)
    await db_session.commit()
    assert b3.id is not None


def test_pii_phone_masking_in_logs():
    masked = _mask_phone("+7 (999) 123-45-67")
    assert "123" not in masked
    assert "45" not in masked
    assert masked == "+79***67"


@pytest.mark.asyncio
async def test_expired_bookings_releases_lock_before_network_io(db_session: AsyncSession):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, MagicMock

    from core.booking_expiration_service import process_expired_bookings
    from core.booking_lock import booking_lock

    target_date = date.today() + timedelta(days=2)
    b = Booking(
        client_user_id=1,
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(10, 0),
        end_time=time(11, 0),
        price=1000.0,
        status="pending",
        client_name="Timeout Client",
        client_phone="+79991112233",
        assignment_deadline=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    db_session.add(b)
    await db_session.commit()

    lock_held_during_io = []

    mock_bot = MagicMock()

    async def fake_send_message(*args, **kwargs):
        lock_held_during_io.append(booking_lock.locked())
        return MagicMock(message_id=999)

    mock_bot.send_message = AsyncMock(side_effect=fake_send_message)
    mock_bot.edit_message_text = AsyncMock(return_value=MagicMock())

    count = await process_expired_bookings(db_session, mock_bot)
    assert count >= 1
    assert len(lock_held_during_io) > 0, "Expected network calls to have been made"
    assert not any(lock_held_during_io), "Network I/O must NOT be executed while _booking_lock is held!"


@pytest.mark.asyncio
async def test_expired_bookings_logs_notification_errors(db_session: AsyncSession, caplog):
    import logging
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, MagicMock

    from core.booking_expiration_service import process_expired_bookings

    target_date = date.today() + timedelta(days=3)
    b = Booking(
        client_user_id=1,
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(11, 0),
        end_time=time(12, 0),
        price=1000.0,
        status="pending",
        client_name="Error Client",
        client_phone="+79991112233",
        assignment_deadline=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    db_session.add(b)
    await db_session.commit()

    mock_bot = MagicMock()
    mock_bot.send_message = AsyncMock(side_effect=RuntimeError("Telegram API down"))
    mock_bot.edit_message_text = AsyncMock(return_value=MagicMock())

    with caplog.at_level(logging.ERROR):
        count = await process_expired_bookings(db_session, mock_bot)
        assert count >= 1
        assert any("Telegram API down" in record.message or "Failed" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_resolve_manual_client_telegram_id_isolates_hash_collisions(db_session: AsyncSession, monkeypatch):
    from sqlalchemy import select

    from core.booking_service import resolve_manual_client_telegram_id
    from core.models import User

    colliding_id = -42424242

    def fake_virtual_id(phone: str, salt: str = "") -> int:
        if not salt:
            return colliding_id
        return colliding_id - int(salt)

    monkeypatch.setattr("core.booking_service.deterministic_virtual_telegram_id", fake_virtual_id)

    target_date = date.today() + timedelta(days=4)
    tg1 = await resolve_manual_client_telegram_id(db_session, "+79001112233")
    b1 = (
        await create_booking(
            session=db_session,
            client_telegram_id=tg1,
            client_name="Client One",
            client_phone="+79001112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(10, 0),
            ignore_lead_time=True,
        )
    ).booking

    tg2 = await resolve_manual_client_telegram_id(db_session, "+79004445566")
    assert tg2 != tg1
    assert tg2 < 0

    b2 = (
        await create_booking(
            session=db_session,
            client_telegram_id=tg2,
            client_name="Client Two",
            client_phone="+79004445566",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(12, 0),
            ignore_lead_time=True,
        )
    ).booking

    assert b1.client_user_id != b2.client_user_id
    u1 = (await db_session.execute(select(User).where(User.id == b1.client_user_id))).scalar_one()
    u2 = (await db_session.execute(select(User).where(User.id == b2.client_user_id))).scalar_one()
    assert u1.full_name == "Client One"
    assert u1.phone == "+79001112233"
    assert u2.full_name == "Client Two"
    assert u2.phone == "+79004445566"

    with pytest.raises(ValueError, match="Конфликт виртуального профиля"):
        await create_booking(
            session=db_session,
            client_telegram_id=tg1,
            client_name="Impostor",
            client_phone="+79004445566",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(14, 0),
            ignore_lead_time=True,
        )


@pytest.mark.asyncio
async def test_claim_and_reassign_handle_slot_integrity_error_cleanly(db_session: AsyncSession, monkeypatch):
    """claim_booking_by_master and admin_reassign_booking must rollback and report slot conflict on IntegrityError."""
    from core.booking_assignment_service import admin_reassign_booking, claim_booking_by_master
    from core.models import Master

    target_date = date.today() + timedelta(days=7)
    m2 = await db_session.get(Master, 2)
    m2.telegram_id = 888999
    await db_session.commit()

    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999123456,
            client_name="Клиент",
            client_phone="+79001234567",
            master_id=0,
            service_id=1,
            booking_date=target_date,
            start_time=time(15, 0),
            ignore_lead_time=True,
        )
    ).booking

    original_error = sqlite3.IntegrityError("BOOKING_MASTER_INTERVAL_OVERLAP")
    original_error.sqlite_errorcode = sqlite3.SQLITE_CONSTRAINT_TRIGGER
    slot_err = IntegrityError("UPDATE bookings ...", {}, original_error)

    async def fail_commit():
        raise slot_err

    monkeypatch.setattr(db_session, "commit", fail_commit)
    booking_id = booking.id

    claim_res = await claim_booking_by_master(db_session, booking_id, master_telegram_id=888999)
    assert claim_res.ok is False
    assert claim_res.booking is None
    assert "другая запись" in claim_res.message

    with pytest.raises(ValueError, match="уже занят"):
        await admin_reassign_booking(db_session, booking_id, new_master_id=2, admin_telegram_id=5568814893)


@pytest.mark.asyncio
async def test_db_trigger_blocks_same_client_overlap_across_masters(db_session: AsyncSession):
    from core.models import Booking

    target_date = date.today() + timedelta(days=8)
    first = (
        await create_booking(
            session=db_session,
            client_telegram_id=999555001,
            client_name="Клиентка Триггер",
            client_phone="+79005550001",
            master_id=1,
            service_id=1,  # 90 min (12:00 - 13:30)
            booking_date=target_date,
            start_time=time(12, 0),
        )
    ).booking

    client_uid = first.client_user_id
    overlapping = Booking(
        client_user_id=client_uid,
        master_id=2,
        service_id=2,  # 30 min (13:00 - 13:30)
        booking_date=target_date,
        start_time=time(13, 0),
        end_time=time(13, 30),
        price=1000,
        status="pending",
        client_name="Клиентка Триггер",
        client_phone="+79005550001",
    )
    db_session.add(overlapping)
    with pytest.raises(IntegrityError, match="BOOKING_CLIENT_INTERVAL_OVERLAP"):
        await db_session.commit()
    await db_session.rollback()

    non_overlapping = Booking(
        client_user_id=client_uid,
        master_id=2,
        service_id=2,
        booking_date=target_date,
        start_time=time(15, 0),
        end_time=time(15, 30),
        price=1000,
        status="pending",
        client_name="Клиентка Триггер",
        client_phone="+79005550001",
    )
    db_session.add(non_overlapping)
    await db_session.commit()

    # Moving the second booking onto an overlapping interval via UPDATE must also fail
    non_overlapping.start_time = time(12, 30)
    non_overlapping.end_time = time(13, 0)
    with pytest.raises(IntegrityError, match="BOOKING_CLIENT_INTERVAL_OVERLAP"):
        await db_session.commit()
    await db_session.rollback()


@pytest.mark.asyncio
async def test_create_booking_maps_client_overlap_trigger_to_conflict_error(
    db_session: AsyncSession, monkeypatch
):
    from sqlalchemy import select

    from core.exceptions import BookingConflictError
    from core.models import User

    target_date = date.today() + timedelta(days=9)
    await create_booking(
        session=db_session,
        client_telegram_id=999555002,
        client_name="Клиентка Гонка",
        client_phone="+79005550002",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(10, 0),
    )
    existing_user = (
        await db_session.execute(select(User).where(User.telegram_id == 999555002))
    ).scalar_one()

    # Simulate another worker bypassing Python overlap check concurrently
    async def bypass_overlap_check(*args, **kwargs):
        return existing_user

    monkeypatch.setattr("core.booking_service._ensure_client_has_no_overlap", bypass_overlap_check)

    with pytest.raises(BookingConflictError, match="уже есть активная запись"):
        await create_booking(
            session=db_session,
            client_telegram_id=999555002,
            client_name="Клиентка Гонка",
            client_phone="+79005550002",
            master_id=2,
            service_id=2,
            booking_date=target_date,
            start_time=time(10, 30),
        )
