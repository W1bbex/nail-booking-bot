from contextlib import asynccontextmanager
from datetime import time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core.booking_service import create_booking
from core.config import get_salon_now
from core.models import Booking, BookingMessage, Master
from handlers import master as handler
from notifiers.booking_notifier import (
    notify_booking_created,
    notify_manual_booking_created,
)
from notifiers.telegram_transport import sync_booking_messages


@pytest.mark.asyncio
async def test_last_master_decline_cancels_booking_and_notifies_client(db_session, monkeypatch):
    masters = list((await db_session.execute(select(Master))).scalars())
    masters[0].telegram_id = 201
    masters[1].is_active = False
    await db_session.commit()
    booking = (
        await create_booking(
            db_session, 999000101, "Synthetic Client", "+70000000000",
            0, 2, get_salon_now().date() + timedelta(days=2), time(12),
        )
    ).booking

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
                      booking_date=get_salon_now().date() + timedelta(days=2),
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
                      booking_date=get_salon_now().date() + timedelta(days=2),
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

    booking = (
        await create_booking(
            db_session,
            999000102,
            "Synthetic Client",
            "+70000000001",
            masters[0].id,
            1,
            get_salon_now().date() + timedelta(days=3),
            time(11),
        )
    ).booking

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

    booking = (
        await create_booking(
            db_session,
            999000103,
            "Manual Client",
            "+70000000002",
            masters[0].id,
            1,
            get_salon_now().date() + timedelta(days=4),
            time(14),
        )
    ).booking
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
    from core.booking_assignment_service import admin_reassign_booking
    from core.config import settings
    from notifiers.booking_notifier import notify_booking_reassigned

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id, masters[1].telegram_id = 401, 402
    await db_session.commit()
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])

    booking = (
        await create_booking(
            db_session,
            999000101,
            "Reassign Client",
            "+70000000003",
            masters[0].id,
            1,
            get_salon_now().date() + timedelta(days=5),
            time(13),
        )
    ).booking

    reassigned = (await admin_reassign_booking(db_session, booking.id, masters[1].id, 9001)).booking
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
    from core.booking_assignment_service import claim_booking_by_master
    from core.config import settings
    from notifiers.booking_notifier import notify_master_claimed

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id, masters[1].telegram_id = 411, 412
    await db_session.commit()
    monkeypatch.setattr(settings, "admin_telegram_ids", [9002])

    booking = (
        await create_booking(
            db_session,
            999000101,
            "Any Master Client",
            "+70000000004",
            0,
            1,
            get_salon_now().date() + timedelta(days=5),
            time(15),
        )
    ).booking
    assert booking.master_id == masters[0].id

    claim_res = await claim_booking_by_master(db_session, booking.id, 412)
    claimed = claim_res.booking
    assert claim_res.ok is True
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
    from notifiers.outbox_store import enqueue_notification
    from notifiers.outbox_worker import process_notification_outbox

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
    from core.config import settings
    from notifiers.outbox_store import enqueue_notification
    from notifiers.outbox_worker import process_notification_outbox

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
async def test_master_claim_sync_redacts_phone_and_skips_declined_master(db_session):
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id, masters[1].telegram_id = 201, 202
    booking = Booking(
        client_user_id=1,
        master_id=2,
        service_id=1,
        booking_date=get_salon_now().date() + timedelta(days=4),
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

    target_date = get_salon_now().date() + timedelta(days=3)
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
    from core.booking_assignment_service import claim_booking_by_master
    from core.booking_service import confirm_booking

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 501
    await db_session.commit()

    b1 = (
        await create_booking(
            db_session, 999000101, "C1", "+70000000012",
            masters[0].id, 1, get_salon_now().date() + timedelta(days=7), time(10),
        )
    ).booking
    c1 = await confirm_booking(db_session, b1.id, 5568814893)
    assert c1.changed is True
    c2 = await confirm_booking(db_session, b1.id, 5568814893)
    assert c2.changed is False

    b2 = (
        await create_booking(
            db_session, 999000101, "C2", "+70000000013",
            0, 1, get_salon_now().date() + timedelta(days=7), time(14),
        )
    ).booking
    cl1 = await claim_booking_by_master(db_session, b2.id, 501)
    assert cl1.ok and cl1.changed is True
    cl2 = await claim_booking_by_master(db_session, b2.id, 501)
    assert cl2.ok and cl2.changed is False


@pytest.mark.asyncio
async def test_admin_transitions_enqueue_outbox_atomically_and_retry_on_tg_failure(
    db_session, client, monkeypatch
):
    import json
    from datetime import datetime, timezone

    from api.app import app
    from core.config import settings
    from core.models import NotificationOutbox
    from handlers import admin as admin_handler
    from notifiers.outbox_worker import process_notification_outbox

    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(admin_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 601
    masters[1].telegram_id = 602
    await db_session.commit()

    base_day = get_salon_now().date() + timedelta(days=8)

    # 1. API /confirm & /cancel with failing Telegram bot -> outbox persists atomically & retries
    b_api = (
        await create_booking(
            db_session, 999000101, "API Client", "+70000000020",
            masters[0].id, 1, base_day, time(10), outbox_event_type=None,
        )
    ).booking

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
    await db_session.refresh(api_rows[0])
    await db_session.refresh(api_rows[1])
    assert api_rows[0].status == "skipped"
    assert api_rows[1].status == "sent"
    sent_texts_api = [
        (c.kwargs.get("text") if "text" in c.kwargs else c.args[1])
        for c in healthy_bot.send_message.await_args_list
    ]
    assert not any("ПОДТВЕРЖДЕНА" in txt for txt in sent_texts_api)

    # 2. Telegram admin handlers: partial assign retry while confirmed, then cancel retry
    b_tg = (
        await create_booking(
            db_session, 999000101, "TG Client", "+70000000021",
            masters[0].id, 1, base_day, time(13), outbox_event_type=None,
        )
    ).booking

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

    tg_rows = list(
        (
            await db_session.execute(
                select(NotificationOutbox)
                .where(NotificationOutbox.booking_id == b_tg.id)
                .order_by(NotificationOutbox.id)
            )
        ).scalars()
    )
    assert [r.event_type for r in tg_rows] == ["booking_confirmed", "booking_reassigned"]
    assert all(r.status == "pending" and r.attempts == 1 for r in tg_rows)
    reassign_payload = json.loads(tg_rows[1].payload_json)
    assert "master_card:602" in reassign_payload.get("handled_keys", [])

    for row in tg_rows:
        row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    retry_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=902)),
        edit_message_text=AsyncMock(),
    )
    assert await process_notification_outbox(db_session, retry_bot) == 2
    for row in tg_rows:
        await db_session.refresh(row)
        assert row.status == "sent"

    sent_ids = [c.kwargs.get("chat_id") or c.args[0] for c in retry_bot.send_message.await_args_list]
    assert 602 not in sent_ids
    assert sent_ids.count(999000101) == 2

    # cancel fails on first send -> retry delivers cancellation
    call_cancel = SimpleNamespace(
        data=f"admin_cancel:{b_tg.id}:today",
        from_user=SimpleNamespace(id=5568814893),
        bot=failing_bot,
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_handler.cb_admin_cancel(call_cancel)

    cancel_row = (
        await db_session.execute(
            select(NotificationOutbox)
            .where(
                NotificationOutbox.booking_id == b_tg.id,
                NotificationOutbox.event_type == "booking_cancelled",
            )
        )
    ).scalar_one()
    assert cancel_row.status == "pending" and cancel_row.attempts == 1
    cancel_row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    cancel_retry_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=903)),
        edit_message_text=AsyncMock(),
    )
    assert await process_notification_outbox(db_session, cancel_retry_bot) == 1
    await db_session.refresh(cancel_row)
    assert cancel_row.status == "sent"
    cancel_sent_ids = [c.kwargs.get("chat_id") or c.args[0] for c in cancel_retry_bot.send_message.await_args_list]
    assert 999000101 in cancel_sent_ids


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
async def test_outbox_atomic_lease_prevents_double_send_and_recovers_expired_processing(
    db_session, monkeypatch
):
    import asyncio
    from datetime import datetime, timezone

    from core.config import settings
    from core.models import NotificationOutbox
    from notifiers.booking_notifier import notify_booking_created
    from notifiers.outbox_store import claim_outbox_entry
    from notifiers.outbox_worker import process_notification_outbox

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
    # Exactly 1 send per recipient (admin 9001, master 301, client 999000101)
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
    assert await claim_outbox_entry(db_session, lease_outbox_id) is True

    blocked_bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1002)))
    await notify_booking_created(
        db_session, blocked_bot, b_lease, client_telegram_id=999000101, outbox_id=lease_outbox_id
    )
    assert blocked_bot.send_message.await_count == 0
    assert await process_notification_outbox(db_session, blocked_bot, limit=10) == 0

    # Expire the processing lease and verify recovery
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
    from datetime import datetime, timezone

    from core.booking_expiration_service import process_expired_bookings
    from core.config import settings
    from core.models import NotificationOutbox
    from notifiers.outbox_worker import process_notification_outbox

    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=11)

    # 1. Expired pending booking -> auto-assigned + outbox row created atomically
    b_auto = (
        await create_booking(
            db_session, 999000101, "Auto Client", "+70000000041",
            0, 2, target_date, time(10), outbox_event_type=None,
        )
    ).booking
    b_auto.assignment_deadline = get_salon_now() - timedelta(minutes=5)

    # 2. Expired awaiting_client_choice -> switched to pending broadcast + outbox row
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

    # 3. Expired booking when auto_assign_on_timeout=False -> booking_expired_cancelled outbox row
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
    from datetime import datetime, timezone

    from core.booking_assignment_service import (
        claim_booking_by_master,
        client_accept_any_master,
        decline_booking_by_master,
    )
    from core.booking_service import complete_booking
    from core.config import settings
    from core.models import NotificationOutbox
    from notifiers.booking_notifier import (
        notify_booking_completed,
        notify_client_accepted_any_master,
        notify_master_claimed,
        notify_master_declined,
    )
    from notifiers.outbox_worker import process_notification_outbox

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
    comp_res = await complete_booking(db_session, b_comp.id, 9001)
    comp_b = comp_res.booking
    comp_outbox_id = comp_res.outbox_id
    assert isinstance(comp_outbox_id, int)
    healthy_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=3001)),
        edit_message_text=AsyncMock(),
    )
    await notify_booking_completed(db_session, healthy_bot, comp_b, outbox_id=comp_outbox_id)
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
    claimed_b = claim_res.booking
    assert claim_res.ok and claimed_b is not None
    claim_outbox_id = claim_res.outbox_id
    await notify_master_claimed(
        db_session, failing_bot, claimed_b, claimer_telegram_id=302, outbox_id=claim_outbox_id
    )

    # 3. decline_booking_by_master (declined_specific) -> 4. client_accept_any_master
    b_dec = (
        await create_booking(
            db_session, 999000101, "Decline Client", "+70000000053",
            masters[0].id, 2, base_day, time(12), outbox_event_type=None,
        )
    ).booking
    dec_res = await decline_booking_by_master(db_session, b_dec.id, 301)
    flow_status = dec_res.message
    dec_b = dec_res.booking
    assert dec_res.ok and flow_status == "declined_specific" and dec_b is not None
    dec_outbox_id = dec_res.outbox_id
    await notify_master_declined(
        db_session, failing_bot, dec_b, flow_status=flow_status, master_name=masters[0].full_name, outbox_id=dec_outbox_id
    )

    acc_res = await client_accept_any_master(db_session, b_dec.id, 999000101)
    acc_b = acc_res.booking
    assert acc_res.ok and acc_b is not None
    acc_outbox_id = acc_res.outbox_id
    await notify_client_accepted_any_master(db_session, failing_bot, acc_b, outbox_id=acc_outbox_id)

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

    booking_obj = await db_session.get(Booking, booking_id)
    kb = client_my_bookings_keyboard([booking_obj])
    buttons = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert f"client_cancel:{booking_id}" in buttons, "Active booking must have cancel button in client keyboard"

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
async def test_outbox_skips_stale_confirmation_after_booking_cancelled(db_session):
    from datetime import datetime, timezone

    from core.booking_service import cancel_booking, confirm_booking
    from core.models import NotificationOutbox
    from notifiers.booking_notifier import notify_booking_confirmed
    from notifiers.outbox_worker import process_notification_outbox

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
    confirmed = confirm_res.booking
    outbox_id = confirm_res.outbox_id
    assert outbox_id is not None

    flaky_bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=RuntimeError("502 Bad Gateway")),
        edit_message_text=AsyncMock(),
    )
    await notify_booking_confirmed(db_session, flaky_bot, confirmed, sync_cards=False, outbox_id=outbox_id)

    # Booking gets cancelled before the outbox retry fires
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
    from datetime import datetime, timezone

    from core.booking_service import confirm_booking
    from core.models import BookingMessage, NotificationOutbox
    from notifiers.booking_notifier import notify_booking_confirmed
    from notifiers.outbox_worker import process_notification_outbox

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
    confirmed = confirm_res.booking
    outbox_id = confirm_res.outbox_id
    assert outbox_id is not None

    # Card 404 is already unmodified (harmless), card 405 hits a transient timeout, client send succeeds
    async def flaky_edit(**kwargs):
        if kwargs["message_id"] == 404:
            raise RuntimeError("Bad Request: message is not modified")
        if kwargs["message_id"] == 405:
            raise RuntimeError("Temporary Telegram timeout")

    first_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=960)),
        edit_message_text=AsyncMock(side_effect=flaky_edit),
    )
    await notify_booking_confirmed(db_session, first_bot, confirmed, sync_cards=True, outbox_id=outbox_id)

    row = await db_session.get(NotificationOutbox, outbox_id)
    assert row is not None
    assert row.status == "pending"
    assert row.attempts == 1

    row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    await db_session.commit()

    retry_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=961)),
        edit_message_text=AsyncMock(),
    )
    await process_notification_outbox(db_session, retry_bot)

    await db_session.refresh(row)
    assert row.status == "sent"
    # Client already received confirmation -> not resent; 404 was harmlessly marked handled -> only 405 retried
    retry_bot.send_message.assert_not_awaited()
    edited_ids = [c.kwargs["message_id"] for c in retry_bot.edit_message_text.await_args_list]
    assert edited_ids == [405]


@pytest.mark.asyncio
async def test_outbox_handled_keys_separates_admin_and_master_roles_in_same_chat(
    db_session, monkeypatch
):
    from datetime import datetime, timezone

    from core.config import settings
    from core.models import NotificationOutbox
    from notifiers.booking_notifier import notify_manual_booking_created
    from notifiers.outbox_worker import process_notification_outbox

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
    booking = created.booking
    outbox_id = created.outbox_id
    assert outbox_id is not None

    # Admin message to dual_role_tg_id has inline_keyboard=None -> succeeds; master card has reply_markup -> fails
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
        booking,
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
    from core.booking_service import confirm_booking
    from core.models import NotificationOutbox
    from notifiers import booking_notifier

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

    await booking_notifier.notify_booking_confirmed(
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


