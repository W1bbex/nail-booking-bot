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

    from core.models import build_booking_version_token

    monkeypatch.setattr(handler, "get_session", session)
    bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
    v_token = build_booking_version_token(booking)
    call = SimpleNamespace(data=f"master_decline:{booking.id}:{v_token}:confirm", from_user=SimpleNamespace(id=201),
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
    await db_session.refresh(tg_rows[0])
    await db_session.refresh(tg_rows[1])
    assert tg_rows[0].status == "skipped"
    assert tg_rows[1].status == "sent"

    sent_ids = [c.kwargs.get("chat_id") or c.args[0] for c in retry_bot.send_message.await_args_list]
    assert 602 not in sent_ids
    assert sent_ids.count(999000101) == 1

    # cancel fails on first send -> retry delivers cancellation
    call_cancel = SimpleNamespace(
        data=f"admin_cancel:{b_tg.id}:today:confirm",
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

    from core.booking_assignment_service import admin_reassign_booking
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
    from notifiers.telegram_transport import sync_booking_messages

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
    from notifiers.telegram_transport import sync_booking_messages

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
