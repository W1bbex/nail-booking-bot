import asyncio
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core.booking_assignment_service import (
    admin_reassign_booking,
    claim_booking_by_master,
    client_accept_any_master,
    decline_booking_by_master,
)
from core.booking_expiration_service import process_expired_bookings
from core.booking_service import cancel_booking, complete_booking, confirm_booking, create_booking
from core.config import get_salon_now, settings
from core.models import BookingMessage, Master, NotificationOutbox
from notifiers import booking_notifier
from notifiers.booking_notifier import (
    notify_booking_completed,
    notify_booking_confirmed,
    notify_booking_created,
    notify_client_accepted_any_master,
    notify_manual_booking_created,
    notify_master_claimed,
    notify_master_declined,
)
from notifiers.outbox_store import (
    claim_outbox_entry,
    claim_outbox_with_lease,
    enqueue_notification,
    sync_outbox_delivery,
)
from notifiers.outbox_worker import process_notification_outbox


@pytest.mark.asyncio
async def test_outbox_permanent_error_fails_fast_and_skips_delivered_chats(db_session, monkeypatch):
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001, 9002])
    booking = (
        await create_booking(
            db_session, 999000101, "Outbox Client", "+70000000010",
            1, 1, get_salon_now().date() + timedelta(days=6), time(11),
            outbox_event_type=None,
        )
    ).booking
    booking.status = "cancelled_by_client"
    await db_session.commit()

    # 1. Permanent failure on all targets fails immediately (attempts=1, status='failed')
    perm_entry = await enqueue_notification(
        db_session,
        "booking_cancelled",
        booking.id,
        {"actor_role": "client", "alert_admins": False, "alert_client": True},
    )

    async def blocked_send(*args, **kwargs):
        raise RuntimeError("Forbidden: bot was blocked by the user")

    blocked_bot = SimpleNamespace(send_message=AsyncMock(side_effect=blocked_send), edit_message_text=AsyncMock())
    await process_notification_outbox(db_session, blocked_bot, limit=1)
    await db_session.refresh(perm_entry)
    assert perm_entry.status == "failed"
    assert perm_entry.attempts == 1

    # 2. Mixed: 9001 succeeds, 9002 transient fails -> retry sends ONLY to 9002
    mix_entry = await enqueue_notification(
        db_session,
        "booking_cancelled",
        booking.id,
        {"actor_role": "client", "alert_admins": True, "alert_client": False},
    )

    async def partial_send(*args, **kwargs):
        cid = kwargs.get("chat_id") if "chat_id" in kwargs else args[0]
        if cid == 9002:
            raise RuntimeError("Temporary timeout")
        return SimpleNamespace(message_id=10)

    partial_bot = SimpleNamespace(send_message=AsyncMock(side_effect=partial_send), edit_message_text=AsyncMock())
    await process_notification_outbox(db_session, partial_bot, limit=1)
    await db_session.refresh(mix_entry)
    assert mix_entry.status == "pending"

    mix_entry.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    ok_bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=11)), edit_message_text=AsyncMock())
    await process_notification_outbox(db_session, ok_bot, limit=1)
    await db_session.refresh(mix_entry)
    assert mix_entry.status == "sent"
    retried = [c.kwargs.get("chat_id") or c.args[0] for c in ok_bot.send_message.await_args_list]
    assert retried == [9002]


@pytest.mark.asyncio
async def test_outbox_updates_oldest_specific_entry_not_newest(db_session, monkeypatch):
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    booking = (
        await create_booking(
            db_session, 999000101, "Dual Outbox", "+70000000011",
            1, 1, get_salon_now().date() + timedelta(days=6), time(13),
            outbox_event_type=None,
        )
    ).booking
    booking.status = "confirmed"
    await db_session.commit()
    older = await enqueue_notification(db_session, "booking_confirmed", booking.id, {"sync_cards": False})
    newer = await enqueue_notification(db_session, "booking_confirmed", booking.id, {"sync_cards": False})

    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=20)))
    await process_notification_outbox(db_session, bot, limit=1)
    await db_session.refresh(older)
    await db_session.refresh(newer)
    assert older.status == "sent"
    assert newer.status == "pending"


@pytest.mark.asyncio
async def test_outbox_atomic_lease_prevents_double_send_and_recovers_expired_processing(
    db_session, monkeypatch
):
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    base_day = get_salon_now().date() + timedelta(days=10)

    # 1. Race between immediate delivery and outbox processor sends only once
    b_race_res = await create_booking(
        db_session, 999000101, "Race Client", "+70000000031",
        masters[0].id, 1, base_day, time(10),
    )
    b_race = b_race_res.booking
    outbox_id = b_race_res.outbox_id
    assert isinstance(outbox_id, int)

    async def slow_send(*args, **kwargs):
        await asyncio.sleep(0.02)
        return SimpleNamespace(message_id=1001)

    race_bot = SimpleNamespace(send_message=AsyncMock(side_effect=slow_send), edit_message_text=AsyncMock())
    await asyncio.gather(
        notify_booking_created(db_session, race_bot, b_race, client_telegram_id=999000101, outbox_id=outbox_id),
        process_notification_outbox(db_session, race_bot, limit=10),
    )
    sent_targets = [c.kwargs.get("chat_id") or c.args[0] for c in race_bot.send_message.await_args_list]
    assert sorted(sent_targets) == sorted([9001, 301, 999000101])

    entry = (
        await db_session.execute(select(NotificationOutbox).where(NotificationOutbox.id == outbox_id))
    ).scalar_one()
    assert entry.status == "sent"
    assert entry.next_attempt_at is None

    # 2. Active lease blocks immediate delivery; expired 'processing' lease recovers
    b_lease_res = await create_booking(
        db_session, 999000101, "Lease Client", "+70000000032",
        masters[0].id, 1, base_day, time(13),
    )
    b_lease = b_lease_res.booking
    lease_outbox_id = b_lease_res.outbox_id
    assert lease_outbox_id is not None
    assert await claim_outbox_entry(db_session, lease_outbox_id) is True

    blocked_bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1002)))
    await notify_booking_created(
        db_session, blocked_bot, b_lease, client_telegram_id=999000101, outbox_id=lease_outbox_id
    )
    assert blocked_bot.send_message.await_count == 0
    assert await process_notification_outbox(db_session, blocked_bot, limit=10) == 0

    lease_row = (
        await db_session.execute(select(NotificationOutbox).where(NotificationOutbox.id == lease_outbox_id))
    ).scalar_one()
    lease_row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    recovery_bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1003)))
    recovered = await process_notification_outbox(db_session, recovery_bot, limit=10)
    assert recovered == 1
    await db_session.refresh(lease_row)
    assert lease_row.status == "sent"
    assert lease_row.next_attempt_at is None
    assert recovery_bot.send_message.await_count == 3


@pytest.mark.asyncio
async def test_expired_bookings_enqueue_outbox_atomically_and_retry_via_outbox(
    db_session, monkeypatch
):
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=11)

    b_auto = (
        await create_booking(
            db_session, 999000101, "Auto Client", "+70000000041",
            0, 2, target_date, time(10), outbox_event_type=None,
        )
    ).booking
    b_auto.assignment_deadline = get_salon_now() - timedelta(minutes=5)

    b_await = (
        await create_booking(
            db_session, 999000101, "Await Client", "+70000000042",
            masters[0].id, 2, target_date, time(12), outbox_event_type=None,
        )
    ).booking
    b_await.status = "awaiting_client_choice"
    b_await.declined_master_ids = str(masters[0].id)
    b_await.client_reassign_deadline = get_salon_now() - timedelta(minutes=5)
    await db_session.commit()

    failing_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=RuntimeError("Transient Telegram failure")),
        edit_message_text=AsyncMock(),
    )
    processed = await process_expired_bookings(db_session, failing_bot)
    assert processed == 2

    rows = list(
        (
            await db_session.execute(
                select(NotificationOutbox)
                .where(NotificationOutbox.booking_id.in_([b_auto.id, b_await.id]))
                .order_by(NotificationOutbox.id)
            )
        ).scalars()
    )
    assert {r.event_type for r in rows} == {"booking_awaiting_broadcast", "booking_auto_assigned"}
    assert all(r.status == "pending" and r.attempts == 1 for r in rows)

    monkeypatch.setattr(settings, "salon", {**settings.salon, "auto_assign_on_timeout": False})
    b_cancel = (
        await create_booking(
            db_session, 999000101, "Expire Cancel", "+70000000043",
            masters[0].id, 2, target_date, time(14), outbox_event_type=None,
        )
    ).booking
    b_cancel.assignment_deadline = get_salon_now() - timedelta(minutes=5)
    await db_session.commit()

    assert await process_expired_bookings(db_session, failing_bot) == 1
    cancel_row = (
        await db_session.execute(
            select(NotificationOutbox).where(NotificationOutbox.booking_id == b_cancel.id)
        )
    ).scalar_one()
    assert cancel_row.event_type == "booking_expired_cancelled"
    assert cancel_row.status == "pending"

    all_rows = rows + [cancel_row]
    for r in all_rows:
        r.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    healthy_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=2001)),
        edit_message_text=AsyncMock(),
    )
    assert await process_notification_outbox(db_session, healthy_bot, limit=10) == 3
    for r in all_rows:
        await db_session.refresh(r)
        assert r.status == "sent"
        assert r.next_attempt_at is None


@pytest.mark.asyncio
async def test_remaining_status_transitions_enqueue_outbox_and_deliver_via_outbox_id(
    db_session, monkeypatch
):
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    base_day = get_salon_now().date() + timedelta(days=12)
    failing_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=RuntimeError("Temporary 503")),
        edit_message_text=AsyncMock(),
    )

    # 1. complete_booking
    b_comp = (
        await create_booking(
            db_session, 999000101, "Complete Client", "+70000000051",
            masters[0].id, 2, base_day, time(10), outbox_event_type=None,
        )
    ).booking
    with monkeypatch.context() as mp:
        mp.setattr("core.booking_service.get_salon_now", lambda: datetime.combine(base_day, time(10, 30)))
        comp_res = await complete_booking(db_session, b_comp.id, 9001)
    comp_outbox_id = comp_res.outbox_id
    assert isinstance(comp_outbox_id, int)
    healthy_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=3001)),
        edit_message_text=AsyncMock(),
    )
    await notify_booking_completed(db_session, healthy_bot, comp_res.booking, outbox_id=comp_outbox_id)
    comp_entry = (
        await db_session.execute(select(NotificationOutbox).where(NotificationOutbox.id == comp_outbox_id))
    ).scalar_one()
    assert comp_entry.event_type == "booking_completed"
    assert comp_entry.status == "sent"

    # 2. claim_booking_by_master
    b_claim = (
        await create_booking(
            db_session, 999000101, "Claim Client", "+70000000052",
            0, 2, base_day, time(11), outbox_event_type=None,
        )
    ).booking
    claim_res = await claim_booking_by_master(db_session, b_claim.id, 302)
    assert claim_res.ok and claim_res.booking is not None
    claim_outbox_id = claim_res.outbox_id
    await notify_master_claimed(
        db_session, failing_bot, claim_res.booking, claimer_telegram_id=302, outbox_id=claim_outbox_id
    )

    # 3. decline_booking_by_master (declined_specific) -> 4. client_accept_any_master
    b_dec = (
        await create_booking(
            db_session, 999000101, "Decline Client", "+70000000053",
            masters[0].id, 2, base_day, time(12), outbox_event_type=None,
        )
    ).booking
    dec_res = await decline_booking_by_master(db_session, b_dec.id, 301)
    assert dec_res.ok and dec_res.message == "declined_specific" and dec_res.booking is not None
    dec_outbox_id = dec_res.outbox_id
    await notify_master_declined(
        db_session, failing_bot, dec_res.booking, flow_status=dec_res.message, master_name=masters[0].full_name, outbox_id=dec_outbox_id
    )

    acc_res = await client_accept_any_master(db_session, b_dec.id, 999000101)
    assert acc_res.ok and acc_res.booking is not None
    acc_outbox_id = acc_res.outbox_id
    await notify_client_accepted_any_master(db_session, failing_bot, acc_res.booking, outbox_id=acc_outbox_id)

    pending_ids = [claim_outbox_id, dec_outbox_id, acc_outbox_id]
    pending_rows = list(
        (
            await db_session.execute(
                select(NotificationOutbox)
                .where(NotificationOutbox.id.in_(pending_ids))
                .order_by(NotificationOutbox.id)
            )
        ).scalars()
    )
    assert [r.event_type for r in pending_rows] == [
        "booking_claimed",
        "booking_declined",
        "client_accepted_any_master",
    ]
    assert all(r.status == "pending" and r.attempts == 1 for r in pending_rows)

    for r in pending_rows:
        r.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    assert await process_notification_outbox(db_session, healthy_bot, limit=10) == 3
    for r in pending_rows:
        await db_session.refresh(r)
        assert r.next_attempt_at is None
    assert [r.status for r in pending_rows] == ["sent", "skipped", "sent"]


@pytest.mark.asyncio
async def test_outbox_skips_stale_confirmation_after_booking_cancelled(db_session):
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
            start_time=time(11, 0),
            outbox_event_type=None,
        )
    ).booking
    confirm_res = await confirm_booking(db_session, booking.id, 5568814893)
    outbox_id = confirm_res.outbox_id
    assert outbox_id is not None

    flaky_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=RuntimeError("502 Bad Gateway")),
        edit_message_text=AsyncMock(),
    )
    await notify_booking_confirmed(db_session, flaky_bot, confirm_res.booking, sync_cards=False, outbox_id=outbox_id)

    await cancel_booking(db_session, booking.id, 5568814893, is_admin_action=True, enqueue_outbox=False)

    outbox_row = await db_session.get(NotificationOutbox, outbox_id)
    assert outbox_row is not None
    outbox_row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    healthy_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=950)),
        edit_message_text=AsyncMock(),
    )
    await process_notification_outbox(db_session, healthy_bot)

    await db_session.refresh(outbox_row)
    assert outbox_row.status == "skipped"
    healthy_bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_outbox_retries_transient_card_sync_error_and_ignores_not_modified(db_session):
    target_date = get_salon_now().date() + timedelta(days=3)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Ольга",
            client_phone="+79991112233",
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(12, 0),
            outbox_event_type=None,
        )
    ).booking
    db_session.add(BookingMessage(booking_id=booking.id, chat_id=5568814893, message_id=404, kind="admin_card"))
    db_session.add(BookingMessage(booking_id=booking.id, chat_id=5568814893, message_id=405, kind="master_card"))
    await db_session.commit()

    confirm_res = await confirm_booking(db_session, booking.id, 5568814893)
    outbox_id = confirm_res.outbox_id
    assert outbox_id is not None

    async def flaky_edit(**kwargs):
        if kwargs["message_id"] == 404:
            raise RuntimeError("Bad Request: message is not modified")
        if kwargs["message_id"] == 405:
            raise RuntimeError("Temporary Telegram timeout")

    first_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=960)),
        edit_message_text=AsyncMock(side_effect=flaky_edit),
    )
    await notify_booking_confirmed(db_session, first_bot, confirm_res.booking, sync_cards=True, outbox_id=outbox_id)

    row = await db_session.get(NotificationOutbox, outbox_id)
    assert row is not None and row.status == "pending" and row.attempts == 1

    row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    retry_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=961)),
        edit_message_text=AsyncMock(),
    )
    await process_notification_outbox(db_session, retry_bot)

    await db_session.refresh(row)
    assert row.status == "sent"
    retry_bot.send_message.assert_not_awaited()
    edited_ids = [c.kwargs["message_id"] for c in retry_bot.edit_message_text.await_args_list]
    assert edited_ids == [405]


@pytest.mark.asyncio
async def test_outbox_handled_keys_separates_admin_and_master_roles_in_same_chat(
    db_session, monkeypatch
):
    dual_role_tg_id = 777555
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893, dual_role_tg_id])
    master = await db_session.get(Master, 1)
    assert master is not None
    master.telegram_id = dual_role_tg_id
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=3)
    created = await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Клиент",
        client_phone="+79991112233",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(15, 0),
        ignore_lead_time=True,
        outbox_event_type="manual_booking_created",
        auto_confirm=True,
        actor_admin_id=5568814893,
    )
    outbox_id = created.outbox_id
    assert outbox_id is not None

    async def split_send(*args, **kwargs):
        if kwargs.get("reply_markup") is not None:
            raise RuntimeError("Transient master card error")
        return SimpleNamespace(message_id=801)

    first_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=split_send),
        edit_message_text=AsyncMock(),
    )
    await notify_manual_booking_created(
        db_session,
        first_bot,
        created.booking,
        actor_admin_id=5568814893,
        outbox_id=outbox_id,
    )

    row = await db_session.get(NotificationOutbox, outbox_id)
    assert row is not None and row.status == "pending"
    row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    retry_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=802)),
        edit_message_text=AsyncMock(),
    )
    await process_notification_outbox(db_session, retry_bot)

    await db_session.refresh(row)
    assert row.status == "sent"
    assert len(retry_bot.send_message.await_args_list) == 1
    call_kwargs = retry_bot.send_message.await_args_list[0].kwargs
    assert call_kwargs["chat_id"] == dual_role_tg_id
    assert call_kwargs.get("reply_markup") is not None


@pytest.mark.asyncio
async def test_notifier_unexpected_exception_records_outbox_retry(db_session, monkeypatch):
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
            start_time=time(16, 0),
            outbox_event_type=None,
        )
    ).booking
    confirm_res = await confirm_booking(db_session, booking.id, 5568814893)
    assert confirm_res.outbox_id is not None

    def crash_template(_booking):
        raise RuntimeError("Template formatting crash")

    monkeypatch.setattr(booking_notifier, "notification_booking_confirmed", crash_template)
    healthy_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=999)),
        edit_message_text=AsyncMock(),
    )

    await notify_booking_confirmed(
        db_session,
        healthy_bot,
        confirm_res.booking,
        sync_cards=False,
        outbox_id=confirm_res.outbox_id,
    )

    row = await db_session.get(NotificationOutbox, confirm_res.outbox_id)
    assert row is not None
    assert row.status == "pending"
    assert row.attempts == 1
    assert row.last_error is not None
    assert "unexpected:Template formatting crash" in row.last_error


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

    await sync_outbox_delivery(
        db_session,
        booking.id,
        "booking_confirmed",
        ["stale error"],
        outbox_id=outbox_id,
        handled_keys={"client:999000101"},
        expected_lease=stale_lease,
    )
    row = await db_session.get(NotificationOutbox, outbox_id)
    assert row is not None and row.status == "processing" and row.attempts == 0 and row.last_error is None

    await sync_outbox_delivery(
        db_session,
        booking.id,
        "booking_confirmed",
        [],
        outbox_id=outbox_id,
        handled_keys={"client:999000101"},
        expected_lease=newer_lease,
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
    processed = await process_expired_bookings(db_session, failing_bot)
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
    assert await process_expired_bookings(db_session, failing_bot) == 1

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
    from core.booking_assignment_service import client_reassign_booking, decline_booking_by_master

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
        "core.booking_assignment_service.get_salon_now",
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
        "core.booking_assignment_service.get_salon_now",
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


@pytest.mark.asyncio
async def test_overdue_assignment_card_omits_decline_keyboard_and_prompt(
    db_session, monkeypatch
):
    from notifiers import telegram_transport

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=4)
    late_booking = (
        await create_booking(
            db_session,
            999000613,
            "Ева",
            "+79996130001",
            masters[0].id,
            1,
            target_date,
            time(16, 0),
            auto_confirm=True,
            outbox_event_type=None,
        )
    ).booking
    monkeypatch.setattr(
        "core.booking_assignment_service.get_salon_now",
        lambda: datetime.combine(late_booking.booking_date, late_booking.end_time) + timedelta(minutes=5),
    )
    late_bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=966)))
    await telegram_transport.notify_assigned_master(db_session, late_bot, late_booking)
    late_call = late_bot.send_message.await_args
    assert late_call.kwargs.get("reply_markup") is None
    assert "форс-мажор" not in late_call.kwargs["text"]


@pytest.mark.asyncio
async def test_outbox_retry_isolated_per_entry_and_stale_lease_atomic_across_sessions(tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from core.models import Base, Booking, Service, User
    from notifiers.outbox_store import sync_outbox_delivery

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])

    db_file = tmp_path / "outbox_isolation.db"
    eng = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=True)

    try:
        async with session_factory() as s_seed:
            u = User(telegram_id=999111222, full_name="Alice", phone="+79990001122")
            m = Master(full_name="Master One", is_active=True, telegram_id=301)
            srv = Service(name="Gel", duration_minutes=60, price=1500, is_active=True)
            s_seed.add_all([u, m, srv])
            await s_seed.flush()
            target_d = get_salon_now().date() + timedelta(days=5)
            b1 = Booking(
                client_user_id=u.id,
                master_id=m.id,
                service_id=srv.id,
                booking_date=target_d,
                start_time=time(10, 0),
                end_time=time(11, 0),
                status="pending",
                client_name="Alice",
                client_phone="+79990001122",
            )
            b2 = Booking(
                client_user_id=u.id,
                master_id=m.id,
                service_id=srv.id,
                booking_date=target_d,
                start_time=time(12, 0),
                end_time=time(13, 0),
                status="pending",
                client_name="Alice",
                client_phone="+79990001122",
            )
            s_seed.add_all([b1, b2])
            await s_seed.flush()
            b1_id, b2_id = int(b1.id), int(b2.id)
            e1 = NotificationOutbox(event_type="booking_created", booking_id=b1_id, payload_json="{}", status="pending")
            e2 = NotificationOutbox(event_type="booking_created", booking_id=b2_id, payload_json="{}", status="pending")
            s_seed.add_all([e1, e2])
            await s_seed.flush()
            e1_id, e2_id = int(e1.id), int(e2.id)
            await s_seed.commit()

        # First run: e1 fails transiently -> next_attempt_at is written, e2 succeeds
        async with session_factory() as s1:
            call_idx = 0

            async def _first_run_send(*_args, **_kwargs):
                nonlocal call_idx
                call_idx += 1
                if call_idx == 1:
                    raise RuntimeError("temp")
                return SimpleNamespace(message_id=10 + call_idx)

            bot1 = SimpleNamespace(
                send_message=AsyncMock(side_effect=_first_run_send),
                edit_message_text=AsyncMock(),
            )
            processed1 = await process_notification_outbox(s1, bot1, limit=10)
            assert processed1 == 2

        # Expire e1 for immediate retry and run twice across fresh AsyncSessions
        async with session_factory() as s_prep:
            r1 = await s_prep.get(NotificationOutbox, e1_id)
            assert r1 is not None and r1.status == "pending"
            r1.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=10)
            await s_prep.commit()

        async with session_factory() as s2:
            bot2 = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("temp2")), edit_message_text=AsyncMock())
            assert await process_notification_outbox(s2, bot2, limit=10) == 1

        async with session_factory() as s_prep2:
            r1b = await s_prep2.get(NotificationOutbox, e1_id)
            assert r1b is not None
            r1b.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=10)
            await s_prep2.commit()

        async with session_factory() as s3:
            bot3 = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=21)), edit_message_text=AsyncMock())
            assert await process_notification_outbox(s3, bot3, limit=10) == 1

        # Cross-session stale lease cannot overwrite committed sent delivery
        async with session_factory() as s_a, session_factory() as s_b:
            r_race = NotificationOutbox(event_type="booking_created", booking_id=b1_id, payload_json="{}", status="pending")
            s_a.add(r_race)
            await s_a.flush()
            race_id = int(r_race.id)
            await s_a.commit()

            lease_a = await claim_outbox_with_lease(s_a, race_id, lease_seconds=0)
            assert lease_a is not None
            await s_a.get(NotificationOutbox, race_id)  # cache old lease in s_a identity map

            lease_b = await claim_outbox_with_lease(s_b, race_id, lease_seconds=90)
            assert lease_b is not None
            ok_b = await sync_outbox_delivery(
                s_b,
                b1_id,
                "booking_created",
                [],
                outbox_id=race_id,
                handled_keys={"client:999111222"},
                expected_lease=lease_b,
            )
            assert ok_b is True

            ok_a = await sync_outbox_delivery(
                s_a,
                b1_id,
                "booking_created",
                ["stale fail"],
                outbox_id=race_id,
                expected_lease=lease_a,
            )
            assert ok_a is False

        async with session_factory() as s_check:
            final_row = await s_check.get(NotificationOutbox, race_id)
            assert final_row is not None and final_row.status == "sent"
            assert "client:999111222" in (final_row.payload_json or "")
            row2 = await s_check.get(NotificationOutbox, e2_id)
            assert row2 is not None and row2.status == "sent"
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_fast_path_dispatch_skips_booking_cancelled_mid_batch(tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from core.booking_expiration_service import process_expired_bookings
    from core.booking_service import cancel_booking
    from core.models import Base, Service, User
    from notifiers.booking_notifier import dispatch_expired_booking_notifications

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    db_file = tmp_path / "batch_cancel.db"
    eng = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

    try:
        async with sm() as s_seed:
            u = User(telegram_id=999000101, full_name="Client", phone="+79990001111")
            m1 = Master(full_name="M1", is_active=True, telegram_id=301)
            m2 = Master(full_name="M2", is_active=True, telegram_id=302)
            srv = Service(name="Gel", duration_minutes=60, price=1500, is_active=True)
            s_seed.add_all([u, m1, m2, srv])
            await s_seed.flush()
            target_d = get_salon_now().date() + timedelta(days=8)
            b1 = (
                await create_booking(
                    s_seed, 999000101, "C1", "+79990001111", 0, srv.id, target_d, time(10, 0), outbox_event_type=None
                )
            ).booking
            b2 = (
                await create_booking(
                    s_seed, 999000101, "C2", "+79990001111", 0, srv.id, target_d, time(14, 0), outbox_event_type=None
                )
            ).booking
            b1.assignment_deadline = get_salon_now() - timedelta(minutes=5)
            b2.assignment_deadline = get_salon_now() - timedelta(minutes=5)
            await s_seed.commit()
            b1_id, b2_id = int(b1.id), int(b2.id)

        async with sm() as s_watch:
            # Run watchdog without bot to get scheduled auto-assignment actions
            processed = await process_expired_bookings(s_watch, None)
            assert processed == 2
            outbox_rows = list(
                (await s_watch.execute(select(NotificationOutbox).order_by(NotificationOutbox.id))).scalars().all()
            )
            assert len(outbox_rows) == 2
            notifications_to_send = [
                (r.event_type, {"booking_id": r.booking_id, "outbox_id": r.id}) for r in outbox_rows
            ]

            sent_texts = []
            cancelled_done = False

            async def slow_send(*args, **kwargs):
                nonlocal cancelled_done
                text = kwargs.get("text") if "text" in kwargs else args[1]
                sent_texts.append(text)
                if not cancelled_done:
                    cancelled_done = True
                    async with sm() as s_cancel:
                        await cancel_booking(s_cancel, b2_id, actor_telegram_id=9001, is_admin_action=True)
                return SimpleNamespace(message_id=500 + len(sent_texts))

            slow_bot = SimpleNamespace(send_message=AsyncMock(side_effect=slow_send), edit_message_text=AsyncMock())
            await dispatch_expired_booking_notifications(s_watch, slow_bot, notifications_to_send)

        async with sm() as s_verify:
            b2_outbox = (
                await s_verify.execute(
                    select(NotificationOutbox).where(
                        NotificationOutbox.booking_id == b2_id,
                        NotificationOutbox.event_type == "booking_auto_assigned",
                    )
                )
            ).scalar_one()
            assert b2_outbox.status == "skipped"
            assert not any(f"#{b2_id}" in t and "ПОДТВЕРЖДЕНА" in t.upper() for t in sent_texts)
            assert any(f"#{b1_id}" in t for t in sent_texts)
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_uneditable_master_claim_pruned_and_reassigned_decliner_gets_cancel(db_session, monkeypatch):
    from core.booking_assignment_service import admin_reassign_booking
    from core.booking_service import cancel_booking
    from notifiers.booking_notifier import notify_booking_confirmed
    from notifiers.telegram_transport import sync_booking_messages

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
        get_salon_now().date() + timedelta(days=5),
        time(15, 0),
        outbox_event_type=None,
    )
    db_session.add(BookingMessage(booking_id=created.booking.id, chat_id=301, message_id=701, kind="master_claim"))
    await db_session.commit()

    confirm_res = await confirm_booking(db_session, created.booking.id, 9001)
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=702)),
        edit_message_text=AsyncMock(side_effect=RuntimeError("Bad Request: message can't be edited")),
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

    # Even if master 1 previously declined, reassigning back to master 1 delivers cancellation sync
    created.booking.declined_master_ids = str(masters[0].id)
    await db_session.commit()
    await admin_reassign_booking(db_session, created.booking.id, masters[0].id, 9001, enqueue_outbox=False)
    await cancel_booking(db_session, created.booking.id, actor_telegram_id=999000101, is_admin_action=False, enqueue_outbox=False)

    cancel_bot = SimpleNamespace(edit_message_text=AsyncMock())
    await sync_booking_messages(db_session, cancel_bot, created.booking.id)
    edited_301 = [c.kwargs for c in cancel_bot.edit_message_text.await_args_list if c.kwargs.get("chat_id") == 301]
    assert len(edited_301) == 1
    assert "отменена" in edited_301[0]["text"].lower()


@pytest.mark.asyncio
async def test_stale_worker_aborts_delivery_when_lease_reclaimed(db_session, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

    from notifiers import booking_notifier
    from notifiers.outbox_store import OUTBOX_LEASE_SECONDS

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    created = await create_booking(
        db_session,
        999000101,
        "Оля",
        "+79991112244",
        masters[0].id,
        1,
        get_salon_now().date() + timedelta(days=5),
        time(16, 0),
        outbox_event_type=None,
    )
    confirm_res = await confirm_booking(db_session, created.booking.id, 9001)
    outbox_id = confirm_res.outbox_id
    assert outbox_id is not None

    engine = AsyncEngine(db_session.get_bind())
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    lease1 = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=OUTBOX_LEASE_SECONDS)
    lease2 = lease1 + timedelta(seconds=120)
    row = await db_session.get(NotificationOutbox, outbox_id)
    assert row is not None
    row.status = "processing"
    row.next_attempt_at = lease1
    await db_session.commit()

    orig_sync = booking_notifier.sync_booking_messages

    async def _reclaim_during_sync(session, bot, booking_id, **kwargs):
        async with maker() as s2:
            other = await s2.get(NotificationOutbox, outbox_id)
            assert other is not None
            other.status = "processing"
            other.next_attempt_at = lease2
            await s2.commit()
        return await orig_sync(session, bot, booking_id, **kwargs)

    monkeypatch.setattr(booking_notifier, "sync_booking_messages", _reclaim_during_sync)

    stale_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=801)),
        edit_message_text=AsyncMock(),
    )
    await booking_notifier.notify_booking_confirmed(
        db_session,
        stale_bot,
        confirm_res.booking,
        sync_cards=True,
        outbox_id=outbox_id,
        _already_claimed=True,
        _claimed_lease=lease1,
    )
    # Must abort before sending duplicate client/master/admin notifications
    assert stale_bot.send_message.await_count == 0
    async with maker() as s_check:
        refreshed = await s_check.get(NotificationOutbox, outbox_id)
        assert refreshed is not None
        assert refreshed.status == "processing"
        assert refreshed.next_attempt_at == lease2


@pytest.mark.asyncio
async def test_malformed_outbox_payload_null_lists_and_non_dict_quarantined(db_session, monkeypatch):
    from notifiers.outbox_worker import process_notification_outbox

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    created = await create_booking(
        db_session,
        999000101,
        "Света",
        "+79991112255",
        masters[0].id,
        1,
        get_salon_now().date() + timedelta(days=5),
        time(17, 0),
        outbox_event_type=None,
    )
    confirm_res = await confirm_booking(db_session, created.booking.id, 9001, enqueue_outbox=False)
    assert confirm_res.booking.status == "confirmed"

    # 1) Dict with null list fields + failing delivery -> repairs lists & increments attempts cleanly
    null_row = NotificationOutbox(
        event_type="booking_confirmed",
        booking_id=created.booking.id,
        payload_json='{"handled_keys": null, "permanent_errors": null}',
        status="pending",
    )
    # 2) Non-dict JSON -> immediately quarantined as failed without blocking valid rows
    corrupt_row = NotificationOutbox(
        event_type="booking_confirmed",
        booking_id=created.booking.id,
        payload_json='["corrupt-array"]',
        status="pending",
    )
    db_session.add_all([null_row, corrupt_row])
    await db_session.commit()

    failing_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=RuntimeError("temporary network failure")),
        edit_message_text=AsyncMock(),
    )
    await process_notification_outbox(db_session, failing_bot)

    await db_session.refresh(null_row)
    await db_session.refresh(corrupt_row)
    assert null_row.status == "pending"
    assert null_row.attempts == 1
    assert '"handled_keys": []' in null_row.payload_json
    assert '"permanent_errors": []' in null_row.payload_json
    assert corrupt_row.status == "failed"
    assert corrupt_row.last_error == "Invalid outbox payload_json structure"


@pytest.mark.asyncio
async def test_outbox_typed_snapshot_and_delivery_outcome_helpers(db_session):
    from notifiers.outbox_store import (
        BookingStalenessSnapshot,
        OutboxDeliveryOutcome,
        enqueue_notification,
        is_booking_event_stale,
        sync_outbox_delivery_outcome,
    )

    target_date = get_salon_now().date() + timedelta(days=4)
    created = await create_booking(
        db_session,
        999000101,
        "Мария",
        "+79991112266",
        1,
        1,
        target_date,
        time(14, 0),
        outbox_event_type=None,
    )
    booking = created.booking
    snap = BookingStalenessSnapshot.from_booking(booking)
    assert is_booking_event_stale("booking_created", {}, snap) is False
    assert is_booking_event_stale("booking_confirmed", {}, snap) is True

    entry = await enqueue_notification(db_session, "booking_created", booking.id, {})
    ok = await sync_outbox_delivery_outcome(
        db_session,
        booking.id,
        "booking_created",
        OutboxDeliveryOutcome(errors=[], handled_keys={"admin:1"}, permanent_errors=[]),
        outbox_id=entry.id,
    )
    assert ok is True
    await db_session.refresh(entry)
    assert entry.status == "sent"
    assert '"handled_keys": ["admin:1"]' in entry.payload_json


@pytest.mark.asyncio
async def test_outbox_worker_registry_and_unknown_event_handling(db_session, monkeypatch):
    from notifiers import booking_notifier, outbox_worker
    from notifiers.outbox_store import enqueue_notification

    expected_events = {
        "booking_created",
        "manual_booking_created",
        "booking_confirmed",
        "booking_cancelled",
        "booking_reassigned",
        "booking_completed",
        "booking_claimed",
        "booking_declined",
        "client_accepted_any_master",
        "booking_awaiting_broadcast",
        "booking_auto_assigned",
        "booking_expired_cancelled",
    }
    assert expected_events <= set(outbox_worker._EVENT_HANDLERS.keys())
    for fn_name in (
        "notify_booking_created",
        "notify_booking_confirmed",
        "notify_booking_cancelled",
        "notify_manual_booking_created",
        "notify_booking_reassigned",
        "notify_booking_completed",
        "notify_client_accepted_any_master",
        "notify_master_claimed",
        "notify_master_declined",
        "notify_booking_awaiting_broadcast",
        "notify_booking_auto_assigned",
        "notify_booking_expired_cancelled",
        "dispatch_expired_booking_notifications",
        "sync_booking_messages",
    ):
        assert callable(getattr(booking_notifier, fn_name))

    created = await create_booking(
        db_session,
        999000101,
        "Алиса",
        "+79991112277",
        1,
        1,
        get_salon_now().date() + timedelta(days=5),
        time(15, 0),
        outbox_event_type=None,
    )
    unknown_row = await enqueue_notification(db_session, "nonexistent_event_type", created.booking.id, {})
    dummy_bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
    monkeypatch.setattr(booking_notifier, "notification_booking_confirmed", lambda _b: "ok")
    processed = await outbox_worker.process_notification_outbox(db_session, dummy_bot)
    assert processed == 1
    await db_session.refresh(unknown_row)
    assert unknown_row.status == "failed"
    assert unknown_row.last_error == "Unknown event_type: nonexistent_event_type"


def test_telegram_errors_classification_and_button_stripping():
    from types import SimpleNamespace

    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    from notifiers.telegram_errors import (
        extract_retry_after_seconds,
        is_harmless_edit_error,
        is_permanent_telegram_error,
        is_unrecoverable_edit_error,
        strip_tg_user_buttons,
    )

    assert is_permanent_telegram_error(RuntimeError("Forbidden: bot was blocked by the user")) is True
    assert is_permanent_telegram_error(RuntimeError("timeout")) is False
    assert is_harmless_edit_error(RuntimeError("Bad Request: message is not modified")) is True
    assert is_unrecoverable_edit_error(RuntimeError("Bad Request: message is not modified")) is False
    assert is_unrecoverable_edit_error(RuntimeError("Bad Request: message to edit not found")) is True

    assert extract_retry_after_seconds(SimpleNamespace(retry_after=2.2)) == 3  # type: ignore[arg-type]
    assert extract_retry_after_seconds(SimpleNamespace(retry_after=True)) is None  # type: ignore[arg-type]

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Написать", url="tg://user?id=12345"),
                InlineKeyboardButton(text="Подтвердить", callback_data="admin_confirm:1"),
            ]
        ]
    )
    stripped = strip_tg_user_buttons(kb)
    assert stripped is not None
    assert [[btn.text for btn in row] for row in stripped.inline_keyboard] == [["Подтвердить"]]
    assert strip_tg_user_buttons(stripped) is None

