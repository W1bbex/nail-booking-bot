from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core.booking_expiration_service import process_expired_bookings
from core.booking_reassign_service import admin_reassign_booking
from core.booking_service import confirm_booking
from core.config import get_salon_now, settings
from core.master_actions_service import decline_booking_by_master
from core.models import BookingMessage, Master, NotificationOutbox
from notifiers import booking_notifier
from notifiers.assignment_notifiers import dispatch_expired_booking_notifications
from notifiers.booking_notifier import (
    notify_booking_confirmed,
)
from notifiers.outbox_store import (
    OutboxDeliveryOutcome,
    claim_outbox_with_lease,
    sync_outbox_delivery_outcome,
)
from notifiers.outbox_worker import process_notification_outbox
from tests.booking_helpers import create_booking, enqueue_notification


@pytest.mark.asyncio
async def test_outbox_429_retry_after_respects_telegram_cooldown(db_session):
    class FakeRetryAfter(Exception):
        def __init__(self, retry_after: int):
            super().__init__(f"TelegramRetryAfter: Flood control exceeded. Retry in {retry_after} seconds")
            self.retry_after = retry_after

    target_date = get_salon_now().date() + timedelta(days=3)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Анна",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(17, 0),
            outbox_event_type=None,
        )
    ).booking
    confirm_res = await confirm_booking(db_session, booking.id, 5568814893)
    assert confirm_res.outbox_id is not None

    rate_limited_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=FakeRetryAfter(120)),
        edit_message_text=AsyncMock(),
    )
    before = datetime.now(timezone.utc)
    await notify_booking_confirmed(
        db_session,
        rate_limited_bot,
        confirm_res.booking,
        sync_cards=False,
        outbox_id=confirm_res.outbox_id,
    )

    row = await db_session.get(NotificationOutbox, confirm_res.outbox_id)
    assert row is not None
    assert row.status == "pending"
    assert row.attempts == 1
    assert row.next_attempt_at is not None
    next_utc = (
        row.next_attempt_at.replace(tzinfo=timezone.utc)
        if row.next_attempt_at.tzinfo is None
        else row.next_attempt_at
    )
    assert (next_utc - before).total_seconds() >= 115

@pytest.mark.asyncio
async def test_outbox_stale_lease_does_not_overwrite_newer_claim(db_session):
    target_date = get_salon_now().date() + timedelta(days=3)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Лена",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(18, 0),
            outbox_event_type=None,
        )
    ).booking
    confirm_res = await confirm_booking(db_session, booking.id, 5568814893)
    outbox_id = confirm_res.outbox_id
    assert outbox_id is not None

    stale_lease = await claim_outbox_with_lease(db_session, outbox_id, lease_seconds=0)
    assert stale_lease is not None
    newer_lease = await claim_outbox_with_lease(db_session, outbox_id, lease_seconds=90)
    assert newer_lease is not None and newer_lease != stale_lease

    await sync_outbox_delivery_outcome(
        db_session,
        booking.id,
        "booking_confirmed",
        OutboxDeliveryOutcome(
            errors=["stale error"],
            handled_keys={"client:999000101"},
            expected_lease=stale_lease,
        ),
        outbox_id=outbox_id,
    )
    row = await db_session.get(NotificationOutbox, outbox_id)
    assert row is not None and row.status == "processing" and row.attempts == 0 and row.last_error is None

    await sync_outbox_delivery_outcome(
        db_session,
        booking.id,
        "booking_confirmed",
        OutboxDeliveryOutcome(
            errors=[],
            handled_keys={"client:999000101"},
            expected_lease=newer_lease,
        ),
        outbox_id=outbox_id,
    )
    await db_session.refresh(row)
    assert row.status == "sent"

@pytest.mark.asyncio
async def test_outbox_worker_skips_stale_booking_created_after_confirmation(db_session, monkeypatch):
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    target_date = get_salon_now().date() + timedelta(days=4)
    created = await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Ира",
        client_phone="+79991112233",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(11, 0),
    )
    assert created.outbox_id is not None

    await confirm_booking(db_session, created.booking.id, 9001, enqueue_outbox=False)

    outbox_row = await db_session.get(NotificationOutbox, created.outbox_id)
    assert outbox_row is not None
    outbox_row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=501)),
        edit_message_text=AsyncMock(),
    )
    await process_notification_outbox(db_session, bot)
    await db_session.refresh(outbox_row)
    assert outbox_row.status == "skipped"
    bot.send_message.assert_not_awaited()

@pytest.mark.asyncio
async def test_outbox_skips_stale_auto_assigned_after_manual_reassign(db_session, monkeypatch):
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    b_auto = (
        await create_booking(
            db_session,
            999000101,
            "Auto Client",
            "+79990004401",
            0,
            1,
            target_date,
            time(11, 0),
            outbox_event_type=None,
        )
    ).booking
    b_auto.assignment_deadline = get_salon_now() - timedelta(minutes=5)
    await db_session.commit()

    failing_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=RuntimeError("Transient Telegram failure")),
        edit_message_text=AsyncMock(),
    )
    processed = await process_expired_bookings(
        db_session,
        failing_bot,
        notification_dispatcher=dispatch_expired_booking_notifications,
    )
    assert processed == 1

    outbox_row = (
        await db_session.execute(
            select(NotificationOutbox).where(
                NotificationOutbox.booking_id == b_auto.id,
                NotificationOutbox.event_type == "booking_auto_assigned",
            )
        )
    ).scalar_one()
    assert outbox_row.status == "pending" and outbox_row.attempts == 1

    await db_session.refresh(b_auto)
    other_master = masters[1] if b_auto.master_id == masters[0].id else masters[0]
    await admin_reassign_booking(db_session, b_auto.id, other_master.id, 9001, enqueue_outbox=False)

    outbox_row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    retry_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=701)),
        edit_message_text=AsyncMock(),
    )
    await process_notification_outbox(db_session, retry_bot)
    await db_session.refresh(outbox_row)
    assert outbox_row.status == "skipped"
    retry_bot.send_message.assert_not_awaited()

@pytest.mark.asyncio
async def test_outbox_skips_stale_auto_assigned_after_circular_reassign_to_same_master(db_session, monkeypatch):
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=6)
    b_auto = (
        await create_booking(
            db_session,
            999000102,
            "Circular Auto Client",
            "+79990004402",
            0,
            1,
            target_date,
            time(12, 0),
            outbox_event_type=None,
        )
    ).booking
    b_auto.assignment_deadline = get_salon_now() - timedelta(minutes=5)
    await db_session.commit()

    failing_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=RuntimeError("Transient Telegram failure")),
        edit_message_text=AsyncMock(),
    )
    assert (
        await process_expired_bookings(
            db_session,
            failing_bot,
            notification_dispatcher=dispatch_expired_booking_notifications,
        )
        == 1
    )

    outbox_row = (
        await db_session.execute(
            select(NotificationOutbox).where(
                NotificationOutbox.booking_id == b_auto.id,
                NotificationOutbox.event_type == "booking_auto_assigned",
            )
        )
    ).scalar_one()

    await db_session.refresh(b_auto)
    initial_master_id = b_auto.master_id
    other_master = masters[1] if initial_master_id == masters[0].id else masters[0]
    await admin_reassign_booking(db_session, b_auto.id, other_master.id, 9001, enqueue_outbox=False)
    await admin_reassign_booking(db_session, b_auto.id, initial_master_id, 9001, enqueue_outbox=False)

    await db_session.refresh(b_auto)
    assert b_auto.master_id == initial_master_id

    outbox_row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    retry_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=702)),
        edit_message_text=AsyncMock(),
    )
    await process_notification_outbox(db_session, retry_bot)
    await db_session.refresh(outbox_row)
    assert outbox_row.status == "skipped"
    retry_bot.send_message.assert_not_awaited()

@pytest.mark.asyncio
async def test_outbox_preserves_partial_permanent_error_history_across_retries(db_session, monkeypatch):
    import json

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001, 9002])
    booking = (
        await create_booking(
            db_session,
            999000103,
            "Audit Client",
            "+79990004403",
            1,
            1,
            get_salon_now().date() + timedelta(days=7),
            time(14, 0),
            outbox_event_type=None,
        )
    ).booking
    booking.status = "cancelled_by_client"
    await db_session.commit()

    entry = await enqueue_notification(
        db_session,
        "booking_cancelled",
        booking.id,
        {"actor_role": "client", "alert_admins": True, "alert_client": False, "sync_cards": False},
    )

    async def mixed_send(*args, **kwargs):
        cid = kwargs.get("chat_id") if "chat_id" in kwargs else args[0]
        if cid == 9001:
            raise RuntimeError("Forbidden: bot was blocked by the user")
        raise RuntimeError("Temporary timeout")

    first_bot = SimpleNamespace(send_message=AsyncMock(side_effect=mixed_send), edit_message_text=AsyncMock())
    await process_notification_outbox(db_session, first_bot, limit=1)
    await db_session.refresh(entry)
    assert entry.status == "pending"
    payload_after_first = json.loads(entry.payload_json)
    assert "admin:9001" in payload_after_first.get("handled_keys", [])
    assert len(payload_after_first.get("permanent_errors", [])) == 1
    assert "9001" in (entry.last_error or "")

    entry.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    retry_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=801)),
        edit_message_text=AsyncMock(),
    )
    await process_notification_outbox(db_session, retry_bot, limit=1)
    await db_session.refresh(entry)
    assert entry.status == "sent"
    assert entry.sent_at is not None
    assert entry.last_error is not None
    assert "Partial permanent errors" in entry.last_error
    assert "9001" in entry.last_error
    sent_targets = [c.kwargs.get("chat_id") or c.args[0] for c in retry_bot.send_message.await_args_list]
    assert sent_targets == [9002]

@pytest.mark.asyncio
async def test_booking_confirmed_delivers_missing_master_card_without_duplicate(db_session, monkeypatch):
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    created = await create_booking(
        db_session,
        999000101,
        "Марина",
        "+79991112233",
        masters[0].id,
        1,
        get_salon_now().date() + timedelta(days=4),
        time(13, 0),
    )
    assert created.outbox_id is not None

    # Admin card sent, master card transiently failed at creation time
    async def flaky_create_send(*args, **kwargs):
        cid = kwargs.get("chat_id") if "chat_id" in kwargs else args[0]
        if cid == 301:
            raise RuntimeError("502 Bad Gateway")
        return SimpleNamespace(message_id=700 + int(cid % 100))

    creation_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=flaky_create_send),
        edit_message_text=AsyncMock(),
    )
    await booking_notifier.notify_booking_created(
        db_session,
        creation_bot,
        created.booking,
        client_telegram_id=999000101,
        outbox_id=created.outbox_id,
    )
    created_row = await db_session.get(NotificationOutbox, created.outbox_id)
    assert created_row is not None and created_row.status == "pending"

    confirm_res = await confirm_booking(db_session, created.booking.id, 9001)
    assert confirm_res.outbox_id is not None

    confirm_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=888)),
        edit_message_text=AsyncMock(),
    )
    await notify_booking_confirmed(
        db_session,
        confirm_bot,
        confirm_res.booking,
        sync_cards=True,
        outbox_id=confirm_res.outbox_id,
    )

    sent_chats = [c.kwargs.get("chat_id") or c.args[0] for c in confirm_bot.send_message.await_args_list]
    assert 301 in sent_chats
    assert 999000101 in sent_chats

    master_cards = list(
        (
            await db_session.execute(
                select(BookingMessage).where(
                    BookingMessage.booking_id == created.booking.id,
                    BookingMessage.chat_id == 301,
                    BookingMessage.kind == "master_card",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(master_cards) == 1

    # Old pending booking_created is skipped as stale
    created_row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()
    await process_notification_outbox(db_session, confirm_bot)
    await db_session.refresh(created_row)
    assert created_row.status == "skipped"

    # Re-running notify_booking_confirmed syncs existing card without duplicate send_message
    confirm_bot.send_message.reset_mock()
    confirm_bot.edit_message_text.reset_mock()
    await notify_booking_confirmed(
        db_session,
        confirm_bot,
        confirm_res.booking,
        sync_cards=True,
        outbox_id=None,
    )
    resent_chats = [c.kwargs.get("chat_id") or c.args[0] for c in confirm_bot.send_message.await_args_list]
    assert 301 not in resent_chats
    edited_chats = [c.kwargs.get("chat_id") for c in confirm_bot.edit_message_text.await_args_list]
    assert 301 in edited_chats

@pytest.mark.asyncio
async def test_outbox_skips_stale_booking_declined_after_reassign_and_second_decline(
    db_session, monkeypatch
):
    from tests.booking_helpers import client_reassign_booking

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[0].full_name = "Алиса"
    masters[1].telegram_id = 302
    masters[1].full_name = "Белла"
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    monkeypatch.setattr(
        "core.booking_service.get_salon_now",
        lambda: datetime.combine(target_date - timedelta(days=1), time(10, 0)),
    )
    monkeypatch.setattr(
        "core.slot_service.get_salon_now",
        lambda: datetime.combine(target_date - timedelta(days=1), time(10, 0)),
    )
    monkeypatch.setattr(
        "core.master_actions_service.get_salon_now",
        lambda: datetime.combine(target_date - timedelta(days=1), time(10, 0)),
    )

    booking = (
        await create_booking(
            db_session,
            999000610,
            "Вера",
            "+79996100001",
            masters[0].id,
            1,
            target_date,
            time(13, 0),
            outbox_event_type=None,
        )
    ).booking

    # Master A declines at 13:00 (queued outbox A stays undelivered/pending)
    dec_a = await decline_booking_by_master(db_session, booking.id, 301, enqueue_outbox=True)
    assert dec_a.ok and dec_a.outbox_id is not None

    # Client reassigns to Master B at 16:00, then Master B also declines at 16:00
    await client_reassign_booking(
        db_session,
        booking.id,
        client_telegram_id=999000610,
        master_id=masters[1].id,
        service_id=1,
        booking_date=target_date,
        start_time=time(16, 0),
        client_name="Вера",
        client_phone="+79996100001",
        enqueue_outbox=False,
    )
    monkeypatch.setattr(
        "core.master_actions_service.get_salon_now",
        lambda: datetime.combine(target_date - timedelta(days=1), time(10, 1)),
    )
    dec_b = await decline_booking_by_master(db_session, booking.id, 302, enqueue_outbox=True)
    assert dec_b.ok and dec_b.outbox_id is not None

    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=911)),
        edit_message_text=AsyncMock(),
    )
    await process_notification_outbox(db_session, bot, limit=10)

    row_a = await db_session.get(NotificationOutbox, dec_a.outbox_id)
    row_b = await db_session.get(NotificationOutbox, dec_b.outbox_id)
    assert row_a is not None and row_a.status == "skipped"
    assert row_b is not None and row_b.status == "sent"

    client_texts = [
        (c.kwargs.get("text") or c.args[1])
        for c in bot.send_message.await_args_list
        if (c.kwargs.get("chat_id") or c.args[0]) == 999000610
    ]
    assert len(client_texts) == 1
    assert "Белла" in client_texts[0]
    assert "16:00" in client_texts[0]
    assert "Алиса" not in client_texts[0]

@pytest.mark.asyncio
async def test_deleted_master_card_prunes_stale_record_and_resends_confirmation(
    db_session, monkeypatch
):
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=4)
    created = await create_booking(
        db_session,
        999000612,
        "Диана",
        "+79996120001",
        masters[0].id,
        1,
        target_date,
        time(14, 0),
        outbox_event_type=None,
    )
    booking = created.booking
    db_session.add(
        BookingMessage(booking_id=booking.id, chat_id=301, message_id=501, kind="master_claim")
    )
    await db_session.commit()

    confirm_res = await confirm_booking(db_session, booking.id, 9001)

    async def edit_raises_not_found(**kwargs):
        if kwargs.get("chat_id") == 301:
            raise RuntimeError("Bad Request: message to edit not found")
        return None

    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=955)),
        edit_message_text=AsyncMock(side_effect=edit_raises_not_found),
    )
    await notify_booking_confirmed(
        db_session,
        bot,
        confirm_res.booking,
        sync_cards=True,
        outbox_id=confirm_res.outbox_id,
    )

    sent_chats = [c.kwargs.get("chat_id") or c.args[0] for c in bot.send_message.await_args_list]
    assert 301 in sent_chats
    tracked_301 = list(
        (
            await db_session.execute(
                select(BookingMessage).where(
                    BookingMessage.booking_id == booking.id,
                    BookingMessage.chat_id == 301,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(tracked_301) == 1
    assert tracked_301[0].message_id == 955 and tracked_301[0].kind == "master_card"


def test_staleness_rejects_cleared_deadline_declined_ids_and_rescheduled_booking_created():
    from datetime import date, datetime, time

    from notifiers.outbox_staleness import BookingStalenessSnapshot, is_booking_event_stale

    declined_payload = {
        "flow_status": "declined_specific",
        "booking_date": "2026-12-30",
        "start_time": "12:00",
        "declined_master_ids": "1",
        "client_reassign_deadline": "2026-12-29T10:10:00.000000",
    }
    # Cleared deadline must be treated as stale
    assert is_booking_event_stale(
        "booking_declined",
        declined_payload,
        BookingStalenessSnapshot(
            status="awaiting_client_choice",
            booking_date=date(2026, 12, 30),
            start_time=time(12, 0),
            declined_master_ids="1",
            client_reassign_deadline=None,
        ),
    ) is True
    # Cleared declined_master_ids must be treated as stale
    assert is_booking_event_stale(
        "booking_declined",
        declined_payload,
        BookingStalenessSnapshot(
            status="awaiting_client_choice",
            booking_date=date(2026, 12, 30),
            start_time=time(12, 0),
            declined_master_ids=None,
            client_reassign_deadline=datetime(2026, 12, 29, 10, 10),
        ),
    ) is True
    # Rescheduled booking_created must be treated as stale when master/slot changed
    assert is_booking_event_stale(
        "booking_created",
        {"booking_date": "2026-12-30", "start_time": "12:00", "master_id": 1},
        BookingStalenessSnapshot(
            status="pending",
            booking_date=date(2026, 12, 30),
            start_time=time(14, 0),
            master_id=2,
        ),
    ) is True

