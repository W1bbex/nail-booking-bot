from contextlib import asynccontextmanager
from datetime import timedelta, time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core.booking_service import create_booking
from core.models import Booking, BookingMessage, Master
from core.slot_service import get_moscow_now
from handlers import master as handler
from notifiers.booking_notifier import (
    notify_booking_created,
    notify_manual_booking_created,
    sync_booking_messages,
)


@pytest.mark.asyncio
async def test_last_master_decline_cancels_booking_and_notifies_client(db_session, monkeypatch):
    masters = list((await db_session.execute(select(Master))).scalars())
    masters[0].telegram_id = 201
    masters[1].is_active = False
    await db_session.commit()
    booking = await create_booking(db_session, 999000101, "Synthetic Client", "+70000000000",
                                   0, 2, get_moscow_now().date() + timedelta(days=2), time(12))

    @asynccontextmanager
    async def session():
        yield db_session

    monkeypatch.setattr(handler, "get_session", session)
    bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
    call = SimpleNamespace(data=f"master_decline:{booking.id}", from_user=SimpleNamespace(id=201),
                           bot=bot, answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock()))
    await handler.cb_master_decline(call)
    assert booking.status == "cancelled_by_admin"
    client_calls = [c for c in bot.send_message.await_args_list if c.args and c.args[0] == 999000101]
    assert len(client_calls) == 1
    assert "отмен" in client_calls[0].args[1].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["cancelled_by_client", "cancelled_by_admin", "completed", "awaiting_client_choice"])
async def test_personal_and_broadcast_master_cards_follow_terminal_status(db_session, status):
    booking = Booking(client_user_id=1, master_id=1, service_id=1,
                      booking_date=get_moscow_now().date() + timedelta(days=2),
                      start_time=time(12), end_time=time(13), price=0, status=status,
                      client_name="Synthetic Client", client_phone="synthetic-contact")
    db_session.add(booking)
    await db_session.commit()
    db_session.add_all([BookingMessage(booking_id=booking.id, chat_id=201, message_id=10, kind="master_card"),
                        BookingMessage(booking_id=booking.id, chat_id=202, message_id=11, kind="master_claim")])
    await db_session.commit()
    bot = SimpleNamespace(edit_message_text=AsyncMock())
    await sync_booking_messages(db_session, bot, booking.id)
    calls = {c.kwargs["chat_id"]: c.kwargs for c in bot.edit_message_text.await_args_list}
    assert set(calls) == {201, 202}
    assert all(c["reply_markup"] is None for c in calls.values())


@pytest.mark.asyncio
async def test_reassigned_personal_card_loses_actions_for_old_master(db_session):
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id, masters[1].telegram_id = 201, 202
    booking = Booking(client_user_id=1, master_id=2, service_id=1,
                      booking_date=get_moscow_now().date() + timedelta(days=2),
                      start_time=time(12), end_time=time(13), price=0, status="confirmed",
                      client_name="Synthetic Client", client_phone="synthetic-contact")
    db_session.add(booking)
    await db_session.commit()
    db_session.add_all([BookingMessage(booking_id=booking.id, chat_id=201, message_id=10, kind="master_card"),
                        BookingMessage(booking_id=booking.id, chat_id=202, message_id=11, kind="master_card")])
    await db_session.commit()
    bot = SimpleNamespace(edit_message_text=AsyncMock())
    await sync_booking_messages(db_session, bot, booking.id)
    calls = {c.kwargs["chat_id"]: c.kwargs for c in bot.edit_message_text.await_args_list}
    assert set(calls) == {201, 202}
    assert calls[201]["reply_markup"] is None
    assert calls[202]["reply_markup"] is not None


@pytest.mark.asyncio
async def test_notify_booking_created_dispatches_admins_master_and_client(db_session, monkeypatch):
    from core.config import settings

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])

    booking = await create_booking(
        db_session,
        999000102,
        "Synthetic Client",
        "+70000000001",
        masters[0].id,
        1,
        get_moscow_now().date() + timedelta(days=3),
        time(11),
    )

    msg_seq = iter([101, 102, 103])

    async def fake_send(*args, **kwargs):
        return SimpleNamespace(message_id=next(msg_seq))

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=fake_send))
    await notify_booking_created(db_session, bot, booking, client_telegram_id=999000102)

    chat_ids = [c.kwargs.get("chat_id") or c.args[0] for c in bot.send_message.await_args_list]
    assert set(chat_ids) == {9001, 301, 999000102}

    tracked = list(
        (await db_session.execute(select(BookingMessage).where(BookingMessage.booking_id == booking.id))).scalars()
    )
    assert {(m.chat_id, m.kind) for m in tracked} == {(9001, "admin_card"), (301, "master_card")}


@pytest.mark.asyncio
async def test_notify_manual_booking_created_excludes_actor_and_logs_failures(db_session, monkeypatch, caplog):
    from sqlalchemy.orm import selectinload
    from core.config import settings

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 302
    await db_session.commit()
    monkeypatch.setattr(settings, "admin_telegram_ids", [5001, 5002])

    booking = await create_booking(
        db_session,
        999000103,
        "Manual Client",
        "+70000000002",
        masters[0].id,
        1,
        get_moscow_now().date() + timedelta(days=4),
        time(14),
    )
    loaded = (
        await db_session.execute(
            select(Booking)
            .options(selectinload(Booking.client_user), selectinload(Booking.master), selectinload(Booking.service))
            .where(Booking.id == booking.id)
        )
    ).scalar_one()

    async def fake_send(*args, **kwargs):
        target = kwargs.get("chat_id") or args[0]
        if target == 5002:
            raise RuntimeError("peer admin unreachable")
        return SimpleNamespace(message_id=777)

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=fake_send))
    with caplog.at_level("WARNING"):
        await notify_manual_booking_created(db_session, bot, loaded, actor_admin_id=5001)

    chat_ids = [c.kwargs.get("chat_id") or c.args[0] for c in bot.send_message.await_args_list]
    assert 5001 not in chat_ids
    assert 5002 in chat_ids
    assert 302 in chat_ids
    assert "Failed to notify admin 5002" in caplog.text

    tracked = list(
        (await db_session.execute(select(BookingMessage).where(BookingMessage.booking_id == booking.id))).scalars()
    )
    assert any(m.chat_id == 302 and m.kind == "master_card" and m.message_id == 777 for m in tracked)


@pytest.mark.asyncio
async def test_admin_reassign_updates_master_relation_and_notifies_new_master(db_session, monkeypatch):
    from core.booking_service import admin_reassign_booking
    from core.config import settings
    from notifiers.booking_notifier import notify_booking_reassigned

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id, masters[1].telegram_id = 401, 402
    await db_session.commit()
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])

    booking = await create_booking(
        db_session,
        999000101,
        "Reassign Client",
        "+70000000003",
        masters[0].id,
        1,
        get_moscow_now().date() + timedelta(days=5),
        time(13),
    )

    reassigned = await admin_reassign_booking(db_session, booking.id, masters[1].id, 9001)
    assert reassigned.master_id == masters[1].id
    assert reassigned.master is not None
    assert reassigned.master.id == masters[1].id

    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=501)),
        edit_message_text=AsyncMock(),
    )
    await notify_booking_reassigned(db_session, bot, reassigned)

    sent_targets = [c.kwargs.get("chat_id") or c.args[0] for c in bot.send_message.await_args_list]
    assert 402 in sent_targets
    assert 401 not in sent_targets
    client_texts = [
        (c.kwargs.get("text") if "text" in c.kwargs else c.args[1])
        for c in bot.send_message.await_args_list
        if (c.kwargs.get("chat_id") or c.args[0]) == 999000101
    ]
    assert len(client_texts) == 1
    assert masters[1].full_name in client_texts[0]
    assert masters[0].full_name not in client_texts[0]


@pytest.mark.asyncio
async def test_master_claim_updates_master_relation_in_client_and_admin_notifications(db_session, monkeypatch):
    from core.booking_service import claim_booking_by_master
    from core.config import settings
    from notifiers.booking_notifier import notify_master_claimed

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id, masters[1].telegram_id = 411, 412
    await db_session.commit()
    monkeypatch.setattr(settings, "admin_telegram_ids", [9002])

    booking = await create_booking(
        db_session,
        999000101,
        "Any Master Client",
        "+70000000004",
        0,
        1,
        get_moscow_now().date() + timedelta(days=5),
        time(15),
    )
    assert booking.master_id == masters[0].id

    ok, _msg, claimed = await claim_booking_by_master(db_session, booking.id, 412)
    assert ok is True
    assert claimed is not None
    assert claimed.master_id == masters[1].id
    assert claimed.master is not None
    assert claimed.master.id == masters[1].id

    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=502)),
        edit_message_text=AsyncMock(),
    )
    await notify_master_claimed(db_session, bot, claimed, claimer_telegram_id=412)

    messages_by_chat = {
        (c.kwargs.get("chat_id") or c.args[0]): (c.kwargs.get("text") if "text" in c.kwargs else c.args[1])
        for c in bot.send_message.await_args_list
    }
    assert masters[1].full_name in messages_by_chat[999000101]
    assert masters[0].full_name not in messages_by_chat[999000101]
    assert masters[1].full_name in messages_by_chat[9002]
    assert masters[0].full_name not in messages_by_chat[9002]


@pytest.mark.asyncio
async def test_outbox_permanent_error_fails_fast_and_skips_delivered_chats(db_session, monkeypatch):
    from datetime import datetime, timezone
    from core.config import settings
    from core.models import NotificationOutbox
    from notifiers.booking_notifier import enqueue_notification, process_notification_outbox

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001, 9002])
    booking = await create_booking(
        db_session, 999000101, "Outbox Client", "+70000000010",
        1, 1, get_moscow_now().date() + timedelta(days=6), time(11),
        outbox_event_type=None,
    )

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
    from core.config import settings
    from core.models import NotificationOutbox
    from notifiers.booking_notifier import enqueue_notification, process_notification_outbox

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    booking = await create_booking(
        db_session, 999000101, "Dual Outbox", "+70000000011",
        1, 1, get_moscow_now().date() + timedelta(days=6), time(13),
        outbox_event_type=None,
    )
    older = await enqueue_notification(db_session, "booking_confirmed", booking.id, {"sync_cards": False})
    newer = await enqueue_notification(db_session, "booking_confirmed", booking.id, {"sync_cards": False})

    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=20)))
    await process_notification_outbox(db_session, bot, limit=1)
    await db_session.refresh(older)
    await db_session.refresh(newer)
    assert older.status == "sent"
    assert newer.status == "pending"


@pytest.mark.asyncio
async def test_master_claim_sync_redacts_phone_and_skips_declined_master(db_session):
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id, masters[1].telegram_id = 201, 202
    booking = Booking(
        client_user_id=1,
        master_id=2,
        service_id=1,
        booking_date=get_moscow_now().date() + timedelta(days=4),
        start_time=time(12),
        end_time=time(13),
        price=2400,
        status="confirmed",
        is_any_master=True,
        declined_master_ids=str(masters[0].id),
        client_name="Скрытый Клиент",
        client_phone="+79995554433",
    )
    db_session.add(booking)
    await db_session.commit()
    db_session.add_all([
        BookingMessage(booking_id=booking.id, chat_id=201, message_id=10, kind="master_claim"),
        BookingMessage(booking_id=booking.id, chat_id=202, message_id=11, kind="master_claim"),
        BookingMessage(booking_id=booking.id, chat_id=999, message_id=12, kind="master_claim"),
    ])
    await db_session.commit()

    bot = SimpleNamespace(edit_message_text=AsyncMock())
    await sync_booking_messages(db_session, bot, booking.id)
    calls = {c.kwargs["chat_id"]: c.kwargs for c in bot.edit_message_text.await_args_list}

    # Declined master (201) card was NOT overwritten
    assert 201 not in calls
    # Non-assigned broadcast recipient (999) does NOT receive client phone or tg://user link
    assert "+79995554433" not in calls[999]["text"]
    assert "tg://user" not in calls[999]["text"]
    # Assigned master (202) gets full details
    assert "+79995554433" in calls[202]["text"]


@pytest.mark.asyncio
async def test_dashboards_cap_length_under_telegram_limit(db_session):
    from ui.dashboards import admin_schedule_dashboard, my_bookings_dashboard

    target_date = get_moscow_now().date() + timedelta(days=3)
    bookings = [
        Booking(
            id=i + 1,
            client_user_id=1,
            master_id=1,
            service_id=1,
            booking_date=target_date,
            start_time=time(10 + (i % 10), 0),
            end_time=time(11 + (i % 10), 0),
            price=2400,
            status="confirmed",
            client_name=f"Очень Длинное Имя Клиента Номер {i}",
            client_phone="+79991112233",
            comment="Комментарий с пожеланиями по покрытию и дизайну ногтей",
        )
        for i in range(30)
    ]
    assert len(my_bookings_dashboard(bookings)) <= 4096
    assert len(admin_schedule_dashboard(bookings, target_date)) <= 4096


@pytest.mark.asyncio
async def test_double_click_confirm_and_claim_flag_idempotent_noop(db_session):
    from core.booking_service import claim_booking_by_master, confirm_booking

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 501
    await db_session.commit()

    b1 = await create_booking(
        db_session, 999000101, "C1", "+70000000012",
        masters[0].id, 1, get_moscow_now().date() + timedelta(days=7), time(10),
    )
    c1 = await confirm_booking(db_session, b1.id, 5568814893)
    assert getattr(c1, "_just_confirmed") is True
    c2 = await confirm_booking(db_session, b1.id, 5568814893)
    assert getattr(c2, "_just_confirmed") is False

    b2 = await create_booking(
        db_session, 999000101, "C2", "+70000000013",
        0, 1, get_moscow_now().date() + timedelta(days=7), time(14),
    )
    ok1, _, cl1 = await claim_booking_by_master(db_session, b2.id, 501)
    assert ok1 and getattr(cl1, "_just_claimed") is True
    ok2, _, cl2 = await claim_booking_by_master(db_session, b2.id, 501)
    assert ok2 and getattr(cl2, "_just_claimed") is False


@pytest.mark.asyncio
async def test_admin_transitions_enqueue_outbox_atomically_and_retry_on_tg_failure(
    db_session, client, monkeypatch
):
    from datetime import datetime, timezone
    import json

    from api.app import app
    from core.config import settings
    from core.models import NotificationOutbox
    from handlers import admin as admin_handler
    from notifiers.booking_notifier import process_notification_outbox

    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(admin_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 601
    masters[1].telegram_id = 602
    await db_session.commit()

    base_day = get_moscow_now().date() + timedelta(days=8)

    # 1. API /confirm & /cancel with failing Telegram bot -> outbox persists atomically & retries
    b_api = await create_booking(
        db_session, 999000101, "API Client", "+70000000020",
        masters[0].id, 1, base_day, time(10), outbox_event_type=None,
    )

    failing_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=RuntimeError("502 Bad Gateway")),
        edit_message_text=AsyncMock(),
    )
    old_app_bot = getattr(app.state, "bot", None)
    app.state.bot = failing_bot
    try:
        resp_confirm = await client.post(
            f"/api/admin/bookings/{b_api.id}/confirm",
            headers={"X-Dev-User-Id": "5568814893"},
        )
        assert resp_confirm.status_code == 200

        resp_cancel = await client.post(
            f"/api/admin/bookings/{b_api.id}/cancel",
            headers={"X-Dev-User-Id": "5568814893"},
        )
        assert resp_cancel.status_code == 200
    finally:
        app.state.bot = old_app_bot

    api_rows = list(
        (
            await db_session.execute(
                select(NotificationOutbox)
                .where(NotificationOutbox.booking_id == b_api.id)
                .order_by(NotificationOutbox.id)
            )
        ).scalars()
    )
    assert [r.event_type for r in api_rows] == ["booking_confirmed", "booking_cancelled"]
    assert all(r.status == "pending" and r.attempts == 1 for r in api_rows)

    for row in api_rows:
        row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    healthy_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=901)),
        edit_message_text=AsyncMock(),
    )
    assert await process_notification_outbox(db_session, healthy_bot) == 2
    for row in api_rows:
        await db_session.refresh(row)
        assert row.status == "sent"

    # 2. Telegram admin handlers (confirm, reassign with partial failure, cancel)
    b_tg = await create_booking(
        db_session, 999000101, "TG Client", "+70000000021",
        masters[0].id, 1, base_day, time(13), outbox_event_type=None,
    )

    # confirm fails completely on first send
    call_confirm = SimpleNamespace(
        data=f"admin_confirm:{b_tg.id}:today",
        from_user=SimpleNamespace(id=5568814893),
        bot=failing_bot,
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_handler.cb_admin_confirm(call_confirm)

    # assign: new master 602 succeeds, client 999000101 fails -> retry must only send to 999000101
    async def partial_assign_send(*args, **kwargs):
        cid = kwargs.get("chat_id") if "chat_id" in kwargs else args[0]
        if cid == 999000101:
            raise RuntimeError("Temporary timeout")
        return SimpleNamespace(message_id=702)

    partial_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=partial_assign_send),
        edit_message_text=AsyncMock(),
    )
    call_assign = SimpleNamespace(
        data=f"admin_assign:{b_tg.id}:{masters[1].id}:today",
        from_user=SimpleNamespace(id=5568814893),
        bot=partial_bot,
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_handler.cb_admin_assign(call_assign)

    # cancel fails on first send
    call_cancel = SimpleNamespace(
        data=f"admin_cancel:{b_tg.id}:today",
        from_user=SimpleNamespace(id=5568814893),
        bot=failing_bot,
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_handler.cb_admin_cancel(call_cancel)

    tg_rows = list(
        (
            await db_session.execute(
                select(NotificationOutbox)
                .where(NotificationOutbox.booking_id == b_tg.id)
                .order_by(NotificationOutbox.id)
            )
        ).scalars()
    )
    assert [r.event_type for r in tg_rows] == [
        "booking_confirmed",
        "booking_reassigned",
        "booking_cancelled",
    ]
    assert all(r.status == "pending" and r.attempts == 1 for r in tg_rows)
    reassign_payload = json.loads(tg_rows[1].payload_json)
    assert 602 in reassign_payload.get("handled_chats", [])

    for row in tg_rows:
        row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    retry_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=902)),
        edit_message_text=AsyncMock(),
    )
    assert await process_notification_outbox(db_session, retry_bot) == 3
    for row in tg_rows:
        await db_session.refresh(row)
        assert row.status == "sent"

    sent_ids = [c.kwargs.get("chat_id") or c.args[0] for c in retry_bot.send_message.await_args_list]
    assert 602 not in sent_ids
    assert sent_ids.count(999000101) == 3


@pytest.mark.asyncio
async def test_manual_booking_api_records_actor_admin_id_for_outbox_retry(
    db_session, client, monkeypatch
):
    from datetime import datetime, timezone
    import json

    from api.app import app
    from core.config import settings
    from core.models import NotificationOutbox
    from notifiers.booking_notifier import process_notification_outbox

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
    target_date = (get_moscow_now().date() + timedelta(days=9)).isoformat()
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

