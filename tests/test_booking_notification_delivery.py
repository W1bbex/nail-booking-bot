from datetime import time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core.config import get_salon_now
from core.models import Booking, BookingMessage, Master
from notifiers.booking_notifier import (
    notify_booking_created,
)
from notifiers.telegram_transport import sync_booking_messages
from tests.booking_helpers import create_booking


@pytest.mark.asyncio
async def test_manual_booking_api_records_actor_admin_id_for_outbox_retry(
    db_session, client, monkeypatch
):
    import json
    from datetime import datetime, timezone

    from api.app import app
    from core.config import settings
    from core.models import NotificationOutbox
    from notifiers.outbox_worker import process_notification_outbox

    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893, 9002])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 401
    await db_session.commit()

    # Master succeeds, peer admin 9002 transiently fails
    async def flaky_manual_send(*args, **kwargs):
        cid = kwargs.get("chat_id") if "chat_id" in kwargs else args[0]
        if cid == 9002:
            raise RuntimeError("502 Peer Admin Timeout")
        return SimpleNamespace(message_id=777)

    flaky_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=flaky_manual_send),
        edit_message_text=AsyncMock(),
    )
    target_date = (get_salon_now().date() + timedelta(days=9)).isoformat()
    old_app_bot = getattr(app.state, "bot", None)
    app.state.bot = flaky_bot
    try:
        resp = await client.post(
            "/api/admin/manual-booking",
            headers={"X-Dev-User-Id": "5568814893"},
            json={
                "master_id": masters[0].id,
                "service_id": 1,
                "date": target_date,
                "start_time": "14:00",
                "client_name": "Ручная Запись",
                "client_phone": "+79990007788",
            },
        )
    finally:
        app.state.bot = old_app_bot

    assert resp.status_code == 200
    booking_id = resp.json()["booking_id"]

    entry = (
        await db_session.execute(
            select(NotificationOutbox).where(NotificationOutbox.booking_id == booking_id)
        )
    ).scalar_one()
    assert entry.event_type == "manual_booking_created"
    assert entry.status == "pending"
    assert entry.attempts == 1
    payload = json.loads(entry.payload_json)
    assert payload.get("actor_admin_id") == 5568814893

    entry.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    retry_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=778)),
        edit_message_text=AsyncMock(),
    )
    assert await process_notification_outbox(db_session, retry_bot) == 1
    await db_session.refresh(entry)
    assert entry.status == "sent"

    retried_targets = [c.kwargs.get("chat_id") or c.args[0] for c in retry_bot.send_message.await_args_list]
    assert retried_targets == [9002]

@pytest.mark.asyncio
async def test_client_booking_receipt_and_admin_cancellation_notifications(
    client,
    db_session,
    monkeypatch: pytest.MonkeyPatch,
):
    from datetime import date
    from unittest.mock import MagicMock

    from api.app import app
    from core.config import settings
    from ui.dashboards import contact_dashboard
    from ui.keyboards import client_my_bookings_keyboard

    mock_bot = MagicMock()
    mock_bot.send_message = AsyncMock()
    monkeypatch.setattr(app.state, "bot", mock_bot, raising=False)

    target_date = (date.today() + timedelta(days=4)).strftime("%Y-%m-%d")

    res = await client.post(
        "/api/bookings",
        json={
            "master_id": 1,
            "service_id": 2,
            "date": target_date,
            "start_time": "14:00",
            "client_name": "Елена",
            "client_phone": "+79993332211",
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res.status_code == 200
    booking_id = res.json()["booking_id"]

    call_chat_ids = [call.kwargs.get("chat_id") for call in mock_bot.send_message.call_args_list]
    assert 999000101 in call_chat_ids, "Client must receive confirmation message in Telegram"

    from core.models import build_booking_version_token

    booking_obj = await db_session.get(Booking, booking_id)
    assert booking_obj is not None
    kb = client_my_bookings_keyboard([booking_obj])
    buttons = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert f"client_cancel:{booking_id}:{build_booking_version_token(booking_obj)}" in buttons, (
        "Active booking must have cancel button in client keyboard"
    )

    mock_bot.send_message.reset_mock()
    res_cancel = await client.post(
        f"/api/bookings/{booking_id}/cancel",
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert res_cancel.status_code == 200

    cancel_calls = [call.kwargs.get("chat_id") for call in mock_bot.send_message.call_args_list]
    assert any(admin_id in cancel_calls for admin_id in settings.admin_telegram_ids), "Admins must be alerted of client cancellation"

    contacts = contact_dashboard()
    assert "@nail_atelier_admin" not in contacts
    assert "3 минуты от метро" not in contacts

@pytest.mark.asyncio
async def test_record_booking_message_failure_keeps_session_clean_and_syncs_outbox(
    db_session, monkeypatch
):
    from sqlalchemy import event as sa_event
    from sqlalchemy.exc import OperationalError

    from core.config import settings
    from core.models import NotificationOutbox

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    target_date = get_salon_now().date() + timedelta(days=4)
    created = await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Мария",
        client_phone="+79991112233",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(12, 0),
    )
    assert created.outbox_id is not None

    fail_once = {"armed": True}

    def fail_on_booking_message(session, _flush_context, _instances):
        if fail_once["armed"] and any(isinstance(obj, BookingMessage) for obj in session.new):
            fail_once["armed"] = False
            raise OperationalError("INSERT booking_messages", {}, Exception("simulated lock"))

    sa_event.listen(db_session.sync_session, "before_flush", fail_on_booking_message)
    try:
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=777)),
            edit_message_text=AsyncMock(),
        )
        await notify_booking_created(
            db_session,
            bot,
            created.booking,
            client_telegram_id=999000101,
            outbox_id=created.outbox_id,
        )
    finally:
        sa_event.remove(db_session.sync_session, "before_flush", fail_on_booking_message)

    row = await db_session.get(NotificationOutbox, created.outbox_id)
    assert row is not None
    assert row.status == "sent"
    assert fail_once["armed"] is False

@pytest.mark.asyncio
async def test_admin_privacy_error_falls_back_without_tg_user_url(db_session, monkeypatch):
    from core.config import settings
    from core.models import NotificationOutbox

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    created = await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Ольга",
        client_phone="+79991112233",
        master_id=masters[0].id,
        service_id=1,
        booking_date=target_date,
        start_time=time(14, 0),
    )

    async def privacy_flaky_send(*args, **kwargs):
        markup = kwargs.get("reply_markup")
        if markup and any(
            getattr(btn, "url", None) and str(btn.url).startswith("tg://user?")
            for row in markup.inline_keyboard
            for btn in row
        ):
            raise RuntimeError("Telegram server says - Bad Request: BUTTON_USER_PRIVACY_RESTRICTED")
        return SimpleNamespace(message_id=810)

    admin_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=privacy_flaky_send),
        edit_message_text=AsyncMock(),
    )
    await notify_booking_created(
        db_session,
        admin_bot,
        created.booking,
        client_telegram_id=999000101,
        outbox_id=created.outbox_id,
    )
    outbox_row = await db_session.get(NotificationOutbox, created.outbox_id)
    assert outbox_row is not None and outbox_row.status == "sent"
    admin_sends = [c for c in admin_bot.send_message.await_args_list if c.kwargs.get("chat_id") == 9001]
    assert len(admin_sends) == 2
    assert not any(
        getattr(btn, "url", None) and str(btn.url).startswith("tg://user?")
        for row in admin_sends[-1].kwargs["reply_markup"].inline_keyboard
        for btn in row
    )

@pytest.mark.asyncio
async def test_circular_reassign_notifies_returning_master(db_session, monkeypatch):
    import json
    from datetime import datetime, timezone

    from core.booking_reassign_service import admin_reassign_booking
    from core.config import settings
    from core.models import NotificationOutbox
    from notifiers.outbox_worker import process_notification_outbox

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    created = await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Ольга",
        client_phone="+79991112233",
        master_id=masters[0].id,
        service_id=1,
        booking_date=target_date,
        start_time=time(15, 0),
        outbox_event_type=None,
    )
    db_session.add(BookingMessage(booking_id=created.booking.id, chat_id=301, message_id=901, kind="master_card"))
    await db_session.commit()

    await admin_reassign_booking(db_session, created.booking.id, masters[1].id, 9001, enqueue_outbox=False)
    back_to_a = await admin_reassign_booking(db_session, created.booking.id, masters[0].id, 9001, enqueue_outbox=True)
    assert back_to_a.outbox_id is not None

    reassign_row = await db_session.get(NotificationOutbox, back_to_a.outbox_id)
    assert reassign_row is not None
    reassign_row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    reassign_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=902)),
        edit_message_text=AsyncMock(),
    )
    await process_notification_outbox(db_session, reassign_bot)

    await db_session.refresh(reassign_row)
    assert reassign_row.status == "sent"
    sent_to = [c.kwargs.get("chat_id") or c.args[0] for c in reassign_bot.send_message.await_args_list]
    assert 301 in sent_to
    assert "master_card:301" in json.loads(reassign_row.payload_json).get("handled_keys", [])

@pytest.mark.asyncio
async def test_sync_booking_messages_redacts_revoked_admin_and_old_master_pii(db_session, monkeypatch):
    from core.config import settings

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 201
    masters[1].telegram_id = 202
    await db_session.commit()

    # Admin 9002 was revoked from allowlist, only 9001 remains
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])

    booking = Booking(
        client_user_id=1,
        master_id=masters[1].id,
        service_id=1,
        booking_date=get_salon_now().date() + timedelta(days=3),
        start_time=time(13, 0),
        end_time=time(14, 0),
        price=1500,
        status="confirmed",
        client_name="Секретный Клиент",
        client_phone="+79998887766",
        comment="Личный комментарий",
    )
    db_session.add(booking)
    await db_session.commit()
    db_session.add_all([
        BookingMessage(booking_id=booking.id, chat_id=9001, message_id=10, kind="admin_card"),
        BookingMessage(booking_id=booking.id, chat_id=9002, message_id=11, kind="admin_card"),
        BookingMessage(booking_id=booking.id, chat_id=201, message_id=12, kind="master_card"),
    ])
    await db_session.commit()

    bot = SimpleNamespace(edit_message_text=AsyncMock())
    await sync_booking_messages(db_session, bot, booking.id)

    calls = {c.kwargs["chat_id"]: c.kwargs for c in bot.edit_message_text.await_args_list}
    assert set(calls) == {9001, 9002, 201}
    assert "+79998887766" in calls[9001]["text"]
    assert "закрыт" in calls[9002]["text"].lower()
    assert "+79998887766" not in calls[9002]["text"]
    assert "Секретный" not in calls[9002]["text"]
    assert calls[9002]["reply_markup"] is None
    assert "+79998887766" not in calls[201]["text"]
    assert "Секретный" not in calls[201]["text"]
    assert "Личный комментарий" not in calls[201]["text"]
    assert calls[201]["reply_markup"] is None

    revoked_rows = list(
        (
            await db_session.execute(
                select(BookingMessage).where(BookingMessage.booking_id == booking.id, BookingMessage.chat_id == 9002)
            )
        ).scalars().all()
    )
    assert revoked_rows == []

@pytest.mark.asyncio
async def test_sync_booking_messages_does_not_hold_sqlite_write_lock_during_edit(tmp_path, monkeypatch):
    import asyncio

    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from core.config import settings
    from core.models import Base, Service, User

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    db_file = tmp_path / "sync_wal_lock.db"
    eng = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")

    @event.listens_for(eng.sync_engine, "connect")
    def _wal_pragmas(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=50")
        cur.close()

    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

    try:
        async with sm() as s_seed:
            u = User(telegram_id=999000101, full_name="Клиент", phone="+79990001111")
            m = Master(full_name="Мастер", is_active=True, telegram_id=301)
            srv = Service(name="Услуга", duration_minutes=60, price=1500, is_active=True)
            s_seed.add_all([u, m, srv])
            await s_seed.flush()
            b = Booking(
                client_user_id=u.id,
                master_id=m.id,
                service_id=srv.id,
                booking_date=get_salon_now().date() + timedelta(days=4),
                start_time=time(11, 0),
                end_time=time(12, 0),
                price=1500,
                status="confirmed",
                client_name="Клиент",
                client_phone="+79990001111",
            )
            s_seed.add(b)
            await s_seed.flush()
            b_id = int(b.id)
            s_seed.add_all([
                BookingMessage(booking_id=b_id, chat_id=9001, message_id=101, kind="admin_card"),
                BookingMessage(booking_id=b_id, chat_id=301, message_id=102, kind="master_card"),
            ])
            await s_seed.commit()

        concurrent_ok = False

        async def slow_or_missing_edit(**kwargs):
            nonlocal concurrent_ok
            if kwargs["message_id"] == 101:
                raise RuntimeError("Bad Request: message to edit not found")
            # During slow second edit, another writer session must NOT hit database is locked
            async with sm() as s_other:
                other_b = await s_other.get(Booking, b_id)
                assert other_b is not None
                other_b.comment = "Concurrent update OK"
                await s_other.commit()
                concurrent_ok = True

        bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=slow_or_missing_edit))
        async with sm() as s_sync:
            errs = await sync_booking_messages(s_sync, bot, b_id)
            assert errs == []
        assert concurrent_ok is True

        async with sm() as s_check:
            remaining = list((await s_check.execute(select(BookingMessage).where(BookingMessage.booking_id == b_id))).scalars().all())
            assert [m.message_id for m in remaining] == [102]
    finally:
        await asyncio.sleep(0)
        await eng.dispose()


@pytest.mark.asyncio
async def test_notify_admins_commits_booking_messages_before_subsequent_io(tmp_path, monkeypatch):
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from core.config import settings
    from core.db_transactions import configure_sqlite_engine
    from core.models import Base, Service, User
    from notifiers.telegram_transport import notify_admins

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    db_file = tmp_path / "notify_commit.db"
    eng = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    configure_sqlite_engine(eng.sync_engine, enable_wal=True, busy_timeout_ms=50, enable_immediate=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

    try:
        async with sm() as s_seed:
            u = User(telegram_id=999111222, full_name="Alice", phone="+79990001122")
            m = Master(full_name="Master One", is_active=True, telegram_id=301)
            srv = Service(name="Gel", duration_minutes=60, price=1500, is_active=True)
            s_seed.add_all([u, m, srv])
            await s_seed.flush()
            b = Booking(
                client_user_id=u.id,
                master_id=m.id,
                service_id=srv.id,
                booking_date=get_salon_now().date() + timedelta(days=5),
                start_time=time(14, 0),
                end_time=time(15, 0),
                status="pending",
                client_name="Alice",
                client_phone="+79990001122",
            )
            s_seed.add(b)
            await s_seed.commit()
            b_id = int(b.id)

        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=555)))
        async with sm() as s_notify:
            errs = await notify_admins(
                bot,
                "Новая запись",
                session=s_notify,
                booking_id=b_id,
                record_kind="admin_card",
            )
            assert errs == []
            # Immediately after notify_admins returns, no write lock may remain open
            async with sm() as s_other:
                other_b = await s_other.get(Booking, b_id)
                assert other_b is not None
                other_b.comment = "Concurrent writer succeeded"
                await s_other.commit()
            # Rolling back s_notify must NOT discard the already-sent BookingMessage row
            await s_notify.rollback()

        async with sm() as s_check:
            saved = list(
                (await s_check.execute(select(BookingMessage).where(BookingMessage.booking_id == b_id))).scalars()
            )
            assert [r.message_id for r in saved] == [555]
    finally:
        await asyncio.sleep(0)
        await eng.dispose()

