from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core.booking_expiration_service import process_expired_bookings
from core.booking_reassign_service import admin_reassign_booking
from core.booking_service import cancel_booking, confirm_booking
from core.config import get_salon_now, settings
from core.models import BookingMessage, Master, NotificationOutbox
from notifiers import booking_notifier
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
        "core.master_actions_service.get_salon_now",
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
            ok_b = await sync_outbox_delivery_outcome(
                s_b,
                b1_id,
                "booking_created",
                OutboxDeliveryOutcome(
                    errors=[],
                    handled_keys={"client:999111222"},
                    expected_lease=lease_b,
                ),
                outbox_id=race_id,
            )
            assert ok_b is True

            ok_a = await sync_outbox_delivery_outcome(
                s_a,
                b1_id,
                "booking_created",
                OutboxDeliveryOutcome(
                    errors=["stale fail"],
                    expected_lease=lease_a,
                ),
                outbox_id=race_id,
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

    from notifiers import delivery_engine

    orig_sync = delivery_engine.sync_booking_messages

    async def _reclaim_during_sync(session, bot, booking_id, **kwargs):
        async with maker() as s2:
            other = await s2.get(NotificationOutbox, outbox_id)
            assert other is not None
            other.status = "processing"
            other.next_attempt_at = lease2
            await s2.commit()
        return await orig_sync(session, bot, booking_id, **kwargs)

    monkeypatch.setattr(delivery_engine, "sync_booking_messages", _reclaim_during_sync)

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
    from notifiers import outbox_worker
    from tests.booking_helpers import enqueue_notification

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


@pytest.mark.asyncio
async def test_sync_outbox_without_outbox_id_requires_pending_status(db_session):
    from notifiers.outbox_store import OutboxDeliveryOutcome, sync_outbox_delivery_outcome

    target_date = get_salon_now().date() + timedelta(days=5)
    created = await create_booking(
        db_session, 999000771, "CAS Test", "+79990007771", 1, 1, target_date, time(11, 0), outbox_event_type=None
    )
    entry = await enqueue_notification(db_session, "booking_created", created.booking.id, {})
    entry_id = entry.id

    orig_execute = db_session.execute
    claimed = {"done": False}

    async def _claim_between_select_and_update(stmt, *args, **kwargs):
        sql = str(stmt)
        if not claimed["done"] and sql.lstrip().upper().startswith("UPDATE NOTIFICATION_OUTBOX"):
            claimed["done"] = True
            from sqlalchemy import update

            await orig_execute(
                update(NotificationOutbox)
                .where(NotificationOutbox.id == entry_id)
                .values(status="processing", next_attempt_at=datetime.now(timezone.utc) + timedelta(seconds=60))
            )
            await db_session.commit()
        return await orig_execute(stmt, *args, **kwargs)

    from unittest.mock import patch

    with patch.object(db_session, "execute", side_effect=_claim_between_select_and_update):
        ok = await sync_outbox_delivery_outcome(
            db_session,
            created.booking.id,
            "booking_created",
            OutboxDeliveryOutcome(errors=[]),
            outbox_id=None,
        )
    assert ok is False
    refreshed = await db_session.get(NotificationOutbox, entry_id)
    assert refreshed is not None and refreshed.status == "processing"


@pytest.mark.asyncio
async def test_run_outbox_notification_enforces_delivery_timeout_below_lease(db_session, monkeypatch):
    import asyncio

    from notifiers import delivery_engine

    monkeypatch.setattr(delivery_engine, "OUTBOX_DELIVERY_TIMEOUT_SECONDS", 0.05)
    target_date = get_salon_now().date() + timedelta(days=5)
    created = await create_booking(
        db_session, 999000772, "Timeout Test", "+79990007772", 1, 1, target_date, time(13, 0), outbox_event_type=None
    )
    entry = await enqueue_notification(db_session, "booking_created", created.booking.id, {})
    entry_id = int(entry.id)

    async def _slow_deliver(_ctx) -> None:
        await asyncio.sleep(5)

    await delivery_engine.run_outbox_notification(
        db_session,
        SimpleNamespace(),
        created.booking,
        "booking_created",
        _slow_deliver,
        outbox_id=entry_id,
        skip_keys=None,
        already_claimed=False,
        error_label="timeout test",
    )
    refreshed = await db_session.get(NotificationOutbox, entry_id)
    assert refreshed is not None
    assert refreshed.status == "pending"
    assert "timeout" in (refreshed.last_error or "").lower()

