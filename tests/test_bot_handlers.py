from contextlib import asynccontextmanager
from datetime import time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Update
from sqlalchemy import select

from core.booking_service import cancel_booking, create_booking
from core.config import get_salon_now, settings
from core.models import BlockedInterval, Booking, BookingMessage, Master, NotificationOutbox
from core.schedule_service import block_time_interval, build_block_fingerprint
from handlers import admin as admin_handler
from handlers import admin_catalog as admin_catalog_handler
from handlers import admin_manual_booking as manual_handler
from handlers import client as client_handler
from handlers import master as master_handler
from ui.notifications import admin_master_claimed_message


@pytest.mark.asyncio
async def test_cb_admin_confirm_uses_outbox_card_sync_on_failure(db_session, monkeypatch):
    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(admin_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    target_date = get_salon_now().date() + timedelta(days=3)
    created = await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Ольга",
        client_phone="+79991112233",
        master_id=1,
        service_id=1,
        booking_date=target_date,
        start_time=time(10, 0),
        outbox_event_type=None,
    )
    booking = created.booking
    db_session.add(BookingMessage(booking_id=booking.id, chat_id=5568814893, message_id=101, kind="admin_card"))
    db_session.add(BookingMessage(booking_id=booking.id, chat_id=301, message_id=102, kind="master_card"))
    await db_session.commit()

    async def fail_master_card_edit(**kwargs):
        if kwargs["message_id"] == 102:
            raise RuntimeError("Transient Telegram error")

    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=201)),
        edit_message_text=AsyncMock(side_effect=fail_master_card_edit),
    )
    call = SimpleNamespace(
        data=f"admin_confirm:{booking.id}:today",
        from_user=SimpleNamespace(id=5568814893),
        bot=bot,
        answer=AsyncMock(),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=5568814893),
            message_id=101,
            edit_text=AsyncMock(),
        ),
    )

    await admin_handler.cb_admin_confirm(call)

    # Own message 101 was skipped in sync_booking_messages; card 102 failed transiently -> outbox stays pending
    edited_ids = [c.kwargs["message_id"] for c in bot.edit_message_text.await_args_list]
    assert edited_ids == [102]
    row = (
        await db_session.execute(
            select(NotificationOutbox).where(
                NotificationOutbox.booking_id == booking.id,
                NotificationOutbox.event_type == "booking_confirmed",
            )
        )
    ).scalar_one()
    assert row.status == "pending"
    assert row.attempts == 1


@pytest.mark.asyncio
async def test_cb_admin_confirm_shows_real_error_when_cancelled(db_session, monkeypatch):
    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(admin_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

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
    await cancel_booking(db_session, booking.id, 999000101, is_admin_action=False, enqueue_outbox=False)

    call = SimpleNamespace(
        data=f"admin_confirm:{booking.id}:today",
        from_user=SimpleNamespace(id=5568814893),
        bot=SimpleNamespace(),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )

    await admin_handler.cb_admin_confirm(call)

    assert call.answer.await_args.kwargs.get("show_alert") is True
    assert "невозможно подтвердить" in call.answer.await_args.args[0].lower()
    call.message.edit_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_cb_master_claim_truncates_alert_and_keeps_card_on_slot_conflict(db_session, monkeypatch):
    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(master_handler, "get_session", session_ctx)
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=4)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Ирина",
            client_phone="+79991112233",
            master_id=0,
            service_id=1,
            booking_date=target_date,
            start_time=time(12, 0),
            outbox_event_type=None,
        )
    ).booking

    # Force a blocked interval conflict with a 180-char reason on master 2
    long_reason = "Обучение_" + ("А" * 175)
    await block_time_interval(
        db_session,
        master_id=masters[1].id,
        block_date=target_date,
        start_time=time(12, 0),
        end_time=time(13, 0),
        reason=long_reason,
    )

    call_conflict = SimpleNamespace(
        data=f"master_claim:{booking.id}",
        from_user=SimpleNamespace(id=302),
        bot=SimpleNamespace(),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await master_handler.cb_master_claim(call_conflict)

    alert_text = call_conflict.answer.await_args.args[0]
    assert len(alert_text) <= 200
    assert call_conflict.answer.await_args.kwargs.get("show_alert") is True
    call_conflict.message.edit_text.assert_not_awaited()

    # Now cancel the booking -> stale_card becomes True -> broadcast card is cleared
    await cancel_booking(db_session, booking.id, 999000101, is_admin_action=False, enqueue_outbox=False)
    call_stale = SimpleNamespace(
        data=f"master_claim:{booking.id}",
        from_user=SimpleNamespace(id=302),
        bot=SimpleNamespace(),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await master_handler.cb_master_claim(call_stale)
    call_stale.message.edit_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_cb_master_claim_skips_own_message_resync_and_formats_empty_phone(db_session, monkeypatch):
    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(master_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=4)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Без телефона",
            client_phone="+79991112233",
            master_id=0,
            service_id=1,
            booking_date=target_date,
            start_time=time(14, 0),
            outbox_event_type=None,
        )
    ).booking
    db_session.add(BookingMessage(booking_id=booking.id, chat_id=301, message_id=555, kind="master_claim"))
    await db_session.commit()

    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=556)),
        edit_message_text=AsyncMock(),
    )
    call = SimpleNamespace(
        data=f"master_claim:{booking.id}",
        from_user=SimpleNamespace(id=301),
        bot=bot,
        answer=AsyncMock(),
        message=SimpleNamespace(chat=SimpleNamespace(id=301), message_id=555, edit_text=AsyncMock()),
    )
    await master_handler.cb_master_claim(call)

    call.message.edit_text.assert_awaited_once()
    assert 555 not in [c.kwargs["message_id"] for c in bot.edit_message_text.await_args_list]

    # Formatting without phone never appends empty '()'
    b_no_phone = Booking(
        id=999,
        client_user_id=1,
        master_id=masters[0].id,
        service_id=1,
        booking_date=target_date,
        start_time=time(16, 0),
        end_time=time(17, 0),
        price=1000,
        status="confirmed",
        client_name="Гость",
        client_phone="",
    )
    b_no_phone.master = masters[0]
    rendered = admin_master_claimed_message(b_no_phone)
    assert "()" not in rendered


@pytest.mark.asyncio
async def test_destructive_bot_callbacks_require_confirm_step(db_session, monkeypatch):
    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(admin_handler, "get_session", session_ctx)
    monkeypatch.setattr(master_handler, "get_session", session_ctx)
    monkeypatch.setattr(admin_catalog_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    b1 = (
        await create_booking(
            db_session, 999000101, "К1", "+79990001111",
            masters[0].id, 1, target_date, time(10, 0), outbox_event_type=None,
        )
    ).booking
    blk = await block_time_interval(
        db_session, master_id=masters[0].id, block_date=target_date, start_time=time(13, 0), end_time=time(14, 0)
    )

    # 1. First tap on admin_cancel / master_decline / admin_unblock shows confirmation without mutating DB
    call_adm_prompt = SimpleNamespace(
        data=f"admin_cancel:{b1.id}:today",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_handler.cb_admin_cancel_prompt(call_adm_prompt)
    kb_adm = call_adm_prompt.message.edit_text.await_args.kwargs["reply_markup"]
    assert f"admin_cancel:{b1.id}:today:confirm" in [b.callback_data for row in kb_adm.inline_keyboard for b in row]
    await db_session.refresh(b1)
    assert b1.status == "pending"

    call_mst_prompt = SimpleNamespace(
        data=f"master_decline:{b1.id}",
        from_user=SimpleNamespace(id=301),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await master_handler.cb_master_decline_prompt(call_mst_prompt)
    kb_mst = call_mst_prompt.message.edit_text.await_args.kwargs["reply_markup"]
    confirm_cbs = [b.callback_data for row in kb_mst.inline_keyboard for b in row]
    assert any(cb.startswith(f"master_decline:{b1.id}:") and cb.endswith(":confirm") for cb in confirm_cbs)

    # Master back restores card
    call_mst_back = SimpleNamespace(
        data=f"master_decline:{b1.id}:back",
        from_user=SimpleNamespace(id=301),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await master_handler.cb_master_decline_back(call_mst_back)
    assert "ЗАКРЕПЛЕНЫ" in call_mst_back.message.edit_text.await_args.args[0] or "Отказаться" in str(
        call_mst_back.message.edit_text.await_args.kwargs["reply_markup"]
    )

    blk_token = build_block_fingerprint(blk)
    call_unb_prompt = SimpleNamespace(
        data=f"admin_unblock:{blk.id}:{blk_token}",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_catalog_handler.cb_admin_unblock_prompt(call_unb_prompt)
    assert await db_session.get(BlockedInterval, blk.id) is not None
    kb_unb = call_unb_prompt.message.edit_text.await_args.kwargs["reply_markup"]
    confirm_unb_cb = kb_unb.inline_keyboard[0][0].callback_data

    # 2. Confirm tap actually executes unblock and admin cancel
    call_unb_confirm = SimpleNamespace(
        data=confirm_unb_cb,
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_catalog_handler.cb_admin_unblock_item(call_unb_confirm)
    assert await db_session.get(BlockedInterval, blk.id) is None

    call_adm_confirm = SimpleNamespace(
        data=f"admin_cancel:{b1.id}:today:confirm",
        from_user=SimpleNamespace(id=5568814893),
        bot=SimpleNamespace(),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_handler.cb_admin_cancel(call_adm_confirm)
    await db_session.refresh(b1)
    assert b1.status == "cancelled_by_admin"


@pytest.mark.asyncio
async def test_fsm_manual_booking_clears_state_and_price_fsm_yields_to_slash_commands(
    db_session, monkeypatch
):
    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(manual_handler, "get_session", session_ctx)
    monkeypatch.setattr(admin_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    target_date = get_salon_now().date() + timedelta(days=5)
    await create_booking(
        db_session, 999000101, "Занято", "+79990001111",
        1, 1, target_date, time(10, 0), outbox_event_type=None,
    )

    storage = MemoryStorage()
    key = StorageKey(bot_id=1, chat_id=5568814893, user_id=5568814893)
    from aiogram.fsm.context import FSMContext

    ctx = FSMContext(storage=storage, key=key)
    await ctx.set_state(manual_handler.AdminManualBookingStates.waiting_manual_client_info)
    await ctx.update_data(master_id=1, service_id=1, date=target_date.isoformat(), time="10:00")

    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=5568814893),
        text="Анна +79992223344",
        bot=SimpleNamespace(),
        answer=AsyncMock(),
    )
    await manual_handler.handle_input_manual_client_info(msg, ctx)
    assert await ctx.get_state() is None
    assert "Не удалось создать запись" in msg.answer.await_args.args[0]

    # Verify Dispatcher routes /manual_book instead of trapping in waiting_service_price
    dp = Dispatcher(storage=storage)
    dp.include_router(admin_handler.admin_router)
    await ctx.set_state(admin_catalog_handler.CatalogAdminStates.waiting_service_price)
    await ctx.update_data(service_id=1)

    sent_payloads = []

    class StubBot:
        id = 1

        async def __call__(self, method, request_timeout=None):
            sent_payloads.append(method)
            return SimpleNamespace(message_id=1)

    update = Update.model_validate(
        {
            "update_id": 1,
            "message": {
                "message_id": 10,
                "date": 1700000000,
                "chat": {"id": 5568814893, "type": "private"},
                "from": {"id": 5568814893, "is_bot": False, "first_name": "Admin"},
                "text": "/manual_book",
                "entities": [{"offset": 0, "length": 12, "type": "bot_command"}],
            },
        }
    )
    try:
        await dp.feed_update(StubBot(), update)
    finally:
        admin_handler.admin_router._parent_router = None
    assert any("РУЧНАЯ ЗАПИСЬ КЛИЕНТА" in str(getattr(m, "text", "")) for m in sent_payloads)
    assert await ctx.get_state() is None


@pytest.mark.asyncio
async def test_admin_block_preset_uses_ascii_callback_and_resolves_reason(db_session, monkeypatch):
    import core.schedule_service  # noqa: F401
    from core.models import BlockedInterval

    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(admin_catalog_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    target_date = get_salon_now().date() + timedelta(days=5)
    choose_call = SimpleNamespace(
        data=f"admin_blk_d:1:{target_date.isoformat()}",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_catalog_handler.cb_block_choose_date(choose_call)

    kb = choose_call.message.edit_text.await_args.kwargs["reply_markup"]
    preset_callbacks = [
        btn.callback_data
        for row in kb.inline_keyboard
        for btn in row
        if btn.callback_data and btn.callback_data.startswith("admin_blk_set:")
    ]
    assert len(preset_callbacks) == 5
    for cb_data in preset_callbacks:
        assert cb_data.isascii()
        assert len(cb_data.encode("utf-8")) <= 64

    dayoff_cb = next(cb for cb in preset_callbacks if cb.endswith(":dayoff"))
    apply_call = SimpleNamespace(
        data=dayoff_cb,
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_catalog_handler.cb_block_apply(apply_call)

    block_row = (
        await db_session.execute(
            select(BlockedInterval).where(
                BlockedInterval.master_id == 1,
                BlockedInterval.booking_date == target_date,
            )
        )
    ).scalar_one()
    assert block_row.reason == "Выходной"


@pytest.mark.asyncio
async def test_cmd_admin_backup_outputs_clean_html_without_raw_emojis(monkeypatch, tmp_path):
    import core.backup as backup_mod

    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])
    fake_backup = tmp_path / "studio_2026.db"
    fake_backup.write_bytes(b"sqlite-backup")
    monkeypatch.setattr(backup_mod, "backup_sqlite_database", lambda: fake_backup)
    monkeypatch.setattr(backup_mod, "get_backup_stats", lambda: {"count": 1, "total_kb": 12.5})

    status_msg = SimpleNamespace(edit_text=AsyncMock())
    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(return_value=status_msg),
    )
    await admin_handler.cmd_admin_backup(msg)

    init_text = msg.answer.await_args.args[0]
    done_text = status_msg.edit_text.await_args.args[0]
    for txt in (init_text, done_text):
        assert "🔄" not in txt and "💾" not in txt and "❌" not in txt
    assert "РЕЗЕРВНОЕ КОПИРОВАНИЕ ЗАВЕРШЕНО" in done_text
    assert "studio_2026.db" in done_text


@pytest.mark.asyncio
async def test_group_chat_cannot_receive_schedule_or_personal_bookings(db_session, monkeypatch):
    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(admin_handler, "get_session", session_ctx)
    monkeypatch.setattr(client_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    sent_payloads = []

    class StubBot:
        id = 1

        async def __call__(self, method, request_timeout=None):
            sent_payloads.append(method)
            return SimpleNamespace(message_id=1)

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(client_handler.client_router)
    dp.include_router(admin_handler.admin_router)
    group_update = Update.model_validate(
        {
            "update_id": 10,
            "message": {
                "message_id": 20,
                "date": 1700000000,
                "chat": {"id": -100123456, "type": "group", "title": "Salon Chat"},
                "from": {"id": 5568814893, "is_bot": False, "first_name": "Admin"},
                "text": "/schedule",
                "entities": [{"offset": 0, "length": 9, "type": "bot_command"}],
            },
        }
    )
    try:
        await dp.feed_update(StubBot(), group_update)
    finally:
        client_handler.client_router._parent_router = None
        admin_handler.admin_router._parent_router = None
    assert sent_payloads == []

    grp_schedule_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=5568814893),
        chat=SimpleNamespace(id=-100123456, type="supergroup"),
        answer=AsyncMock(),
    )
    await admin_handler.handle_cmd_schedule(grp_schedule_msg)
    grp_schedule_msg.answer.assert_not_awaited()

    grp_bookings_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=999000101),
        chat=SimpleNamespace(id=-100123456, type="group"),
        answer=AsyncMock(),
    )
    await client_handler.handle_cmd_bookings(grp_bookings_msg)
    grp_bookings_msg.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_master_decline_prompt_and_back_reject_unauthorized_user(db_session, monkeypatch):
    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(master_handler, "get_session", session_ctx)
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Секретный Клиент",
            client_phone="+79991112233",
            master_id=masters[0].id,
            service_id=1,
            booking_date=target_date,
            start_time=time(15, 0),
            outbox_event_type=None,
        )
    ).booking

    for bad_user_id in (999888, 302):
        prompt_call = SimpleNamespace(
            data=f"master_decline:{booking.id}",
            from_user=SimpleNamespace(id=bad_user_id),
            answer=AsyncMock(),
            message=SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=bad_user_id, type="private")),
        )
        await master_handler.cb_master_decline_prompt(prompt_call)
        assert prompt_call.answer.await_args.kwargs.get("show_alert") is True
        prompt_call.message.edit_text.assert_not_awaited()

        back_call = SimpleNamespace(
            data=f"master_decline:{booking.id}:back",
            from_user=SimpleNamespace(id=bad_user_id),
            answer=AsyncMock(),
            message=SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=bad_user_id, type="private")),
        )
        await master_handler.cb_master_decline_back(back_call)
        assert back_call.answer.await_args.kwargs.get("show_alert") is True
        back_call.message.edit_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_master_decline_prompt_and_back_strip_actions_after_visit_ends(
    db_session, monkeypatch
):
    from datetime import datetime

    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(master_handler, "get_session", session_ctx)
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Прошедший Визит",
            client_phone="+79991112233",
            master_id=masters[0].id,
            service_id=1,
            booking_date=target_date,
            start_time=time(14, 0),
            auto_confirm=True,
            outbox_event_type=None,
        )
    ).booking

    after_end = datetime.combine(booking.booking_date, booking.end_time) + timedelta(minutes=5)
    monkeypatch.setattr("core.booking_assignment_service.get_salon_now", lambda: after_end)

    prompt_call = SimpleNamespace(
        data=f"master_decline:{booking.id}",
        from_user=SimpleNamespace(id=301),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=301, type="private")),
    )
    await master_handler.cb_master_decline_prompt(prompt_call)
    assert prompt_call.answer.await_args.kwargs.get("show_alert") is True
    assert "окончания" in prompt_call.answer.await_args.args[0]
    prompt_call.message.edit_text.assert_awaited_once()
    assert "confirm" not in str(prompt_call.message.edit_text.await_args.kwargs.get("reply_markup"))

    back_call = SimpleNamespace(
        data=f"master_decline:{booking.id}:back",
        from_user=SimpleNamespace(id=301),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=301, type="private")),
    )
    await master_handler.cb_master_decline_back(back_call)
    back_call.message.edit_text.assert_awaited_once()
    assert back_call.message.edit_text.await_args.kwargs.get("reply_markup") is None


def test_client_reassign_choice_keyboard_links_booking_id():
    from ui.keyboards import client_reassign_choice_keyboard

    kb = client_reassign_choice_keyboard(77, webapp_url="https://studio.example.com")
    web_btn = kb.inline_keyboard[1][0]
    assert web_btn.web_app is not None
    assert "reassign_booking_id=77" in web_btn.web_app.url


@pytest.mark.asyncio
async def test_admin_block_fullday_preset_uses_salon_work_hours(monkeypatch):
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])
    monkeypatch.setattr(
        settings,
        "booking",
        {**settings.booking, "work_start_hour": 9, "work_end_hour": 22},
    )

    target_date = get_salon_now().date() + timedelta(days=5)
    choose_call = SimpleNamespace(
        data=f"admin_blk_d:1:{target_date.isoformat()}",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_catalog_handler.cb_block_choose_date(choose_call)
    blk_kb = choose_call.message.edit_text.await_args.kwargs["reply_markup"]
    fullday_btn = next(
        btn
        for row in blk_kb.inline_keyboard
        for btn in row
        if "Весь день" in (btn.text or "")
    )
    assert "09:00 — 22:00" in fullday_btn.text
    assert ":0900:2200:dayoff" in (fullday_btn.callback_data or "")


@pytest.mark.asyncio
async def test_admin_service_toggle_callback_is_idempotent(db_session, monkeypatch):
    from core.catalog_service import get_service_by_id
    from ui.keyboards import admin_service_item_keyboard

    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(admin_catalog_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    srv = await get_service_by_id(db_session, 1)
    assert srv is not None
    srv.is_active = True
    await db_session.commit()
    item_kb = admin_service_item_keyboard(srv.id, True)
    toggle_cb = item_kb.inline_keyboard[1][0].callback_data
    assert toggle_cb == f"admin_srv_toggle:{srv.id}:0"

    for _ in range(2):
        toggle_call = SimpleNamespace(
            data=toggle_cb,
            from_user=SimpleNamespace(id=5568814893),
            answer=AsyncMock(),
            message=SimpleNamespace(edit_text=AsyncMock()),
        )
        await admin_catalog_handler.cb_service_toggle(toggle_call)
        reloaded = await get_service_by_id(db_session, srv.id)
        assert reloaded is not None and reloaded.is_active is False


@pytest.mark.asyncio
async def test_manual_booking_step2_preserves_kopeks_with_format_money(db_session, monkeypatch):
    from decimal import Decimal

    import handlers.admin_manual_booking as manual_handler
    from core.models import Service

    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(manual_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    svc_kopeks = Service(
        category="Дизайн",
        name="Слайдер",
        duration_minutes=30,
        price=Decimal("350.50"),
        is_active=True,
    )
    db_session.add(svc_kopeks)
    await db_session.commit()

    mb_call = SimpleNamespace(
        data="admin_mb_m:1",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await manual_handler.cb_manual_book_master(mb_call)
    mb_kb = mb_call.message.edit_text.await_args.kwargs["reply_markup"]
    slider_btn = next(
        btn
        for row in mb_kb.inline_keyboard
        for btn in row
        if "Слайдер" in (btn.text or "")
    )
    assert "350,50 ₽" in slider_btn.text


@pytest.mark.asyncio
async def test_stale_and_legacy_unblock_confirmations_do_not_delete_new_interval(
    db_session, monkeypatch
):
    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(admin_catalog_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    target_date = get_salon_now().date() + timedelta(days=6)
    old_blk = await block_time_interval(
        db_session,
        master_id=1,
        block_date=target_date,
        start_time=time(10, 0),
        end_time=time(11, 0),
        reason="Анна",
    )
    reused_id = old_blk.id
    old_token = build_block_fingerprint(old_blk)

    # Another admin deletes old_blk and inserts a replacement interval reusing the same row ID
    await db_session.delete(old_blk)
    await db_session.commit()
    new_blk = BlockedInterval(
        id=reused_id,
        master_id=2,
        booking_date=target_date + timedelta(days=1),
        start_time=time(12, 0),
        end_time=time(14, 0),
        reason="Кира",
    )
    db_session.add(new_blk)
    await db_session.commit()

    stale_confirm = SimpleNamespace(
        data=f"admin_unblock:{reused_id}:{old_token}:confirm",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_catalog_handler.cb_admin_unblock_item(stale_confirm)
    assert stale_confirm.answer.await_args.kwargs.get("show_alert") is True
    assert await db_session.get(BlockedInterval, reused_id) is not None

    legacy_confirm = SimpleNamespace(
        data=f"admin_unblock:{reused_id}:confirm",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_catalog_handler.cb_admin_unblock_item(legacy_confirm)
    assert legacy_confirm.answer.await_args.kwargs.get("show_alert") is True
    assert await db_session.get(BlockedInterval, reused_id) is not None


@pytest.mark.asyncio
async def test_legacy_service_toggle_without_target_state_refreshes_card_without_mutation(
    db_session, monkeypatch
):
    from core.catalog_service import get_service_by_id

    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(admin_catalog_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    srv = await get_service_by_id(db_session, 1)
    assert srv is not None
    srv.is_active = False
    await db_session.commit()

    legacy_call = SimpleNamespace(
        data=f"admin_srv_toggle:{srv.id}",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_catalog_handler.cb_service_toggle(legacy_call)

    reloaded = await get_service_by_id(db_session, srv.id)
    assert reloaded is not None and reloaded.is_active is False
    assert legacy_call.answer.await_args.kwargs.get("show_alert") is True
    refreshed_kb = legacy_call.message.edit_text.await_args.kwargs["reply_markup"]
    assert refreshed_kb.inline_keyboard[1][0].callback_data == f"admin_srv_toggle:{srv.id}:1"


@pytest.mark.asyncio
async def test_manual_booking_step3_respects_horizon_days_inclusively_and_paginates(monkeypatch):
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])
    base_today = get_salon_now().date()

    # Default horizon 14 -> 15 dates (today .. today+14)
    monkeypatch.setattr(settings, "booking", {**settings.booking, "horizon_days": 14})
    call_14 = SimpleNamespace(
        data="admin_mb_s:1:1",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await manual_handler.cb_manual_book_service(call_14)
    cbs_14 = [
        btn.callback_data
        for row in call_14.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        for btn in row
        if (btn.callback_data or "").startswith("admin_mb_d:")
    ]
    assert len(cbs_14) == 15
    assert cbs_14[-1].endswith((base_today + timedelta(days=14)).isoformat())

    # Short horizon 3 -> 4 dates
    monkeypatch.setattr(settings, "booking", {**settings.booking, "horizon_days": 3})
    call_3 = SimpleNamespace(
        data="admin_mb_s:1:1",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await manual_handler.cb_manual_book_service(call_3)
    cbs_3 = [
        btn.callback_data
        for row in call_3.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        for btn in row
        if (btn.callback_data or "").startswith("admin_mb_d:")
    ]
    assert len(cbs_3) == 4

    # Long horizon 20 -> paginates across pages
    monkeypatch.setattr(settings, "booking", {**settings.booking, "horizon_days": 20})
    call_p1 = SimpleNamespace(
        data="admin_mb_s:1:1:1",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await manual_handler.cb_manual_book_service(call_p1)
    p1_cbs = [
        btn.callback_data
        for row in call_p1.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        for btn in row
    ]
    date_cbs_p1 = [cb for cb in p1_cbs if cb.startswith("admin_mb_d:")]
    assert len(date_cbs_p1) == 6
    assert date_cbs_p1[-1].endswith((base_today + timedelta(days=20)).isoformat())
    assert "admin_mb_s:1:1:0" in p1_cbs


@pytest.mark.asyncio
async def test_stale_decline_and_client_cancel_confirm_rejected_after_reschedule(
    db_session, monkeypatch
):
    from core.booking_assignment_service import (
        admin_reassign_booking,
        client_reassign_booking,
        decline_booking_by_master,
    )
    from core.models import build_booking_version_token

    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(master_handler, "get_session", session_ctx)
    monkeypatch.setattr(client_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [9001])

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    masters[1].telegram_id = 302
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=5)
    b = (
        await create_booking(
            db_session,
            999000101,
            "Алиса",
            "+79991112233",
            masters[0].id,
            1,
            target_date,
            time(14, 0),
            outbox_event_type=None,
        )
    ).booking
    old_ver = build_booking_version_token(b)

    # Decline -> awaiting_client_choice -> client reschedules to 16:00 with same master -> master claims or reassigned
    await decline_booking_by_master(db_session, b.id, 301, enqueue_outbox=False)
    b.declined_master_ids = None
    await db_session.commit()
    await client_reassign_booking(
        db_session,
        b.id,
        999000101,
        master_id=masters[0].id,
        service_id=1,
        booking_date=target_date,
        start_time=time(16, 0),
        client_name="Алиса",
        client_phone="+79991112233",
        enqueue_outbox=False,
    )
    await admin_reassign_booking(db_session, b.id, masters[0].id, 9001, enqueue_outbox=False)

    # Old master decline confirmation (and old prompt token) from 14:00 must be rejected for 16:00
    old_confirm = SimpleNamespace(
        data=f"master_decline:{b.id}:{old_ver}:confirm",
        from_user=SimpleNamespace(id=301),
        bot=SimpleNamespace(),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=301, type="private")),
    )
    await master_handler.cb_master_decline(old_confirm)
    assert old_confirm.answer.await_args.kwargs.get("show_alert") is True
    await db_session.refresh(b)
    assert b.status == "confirmed" and b.start_time == time(16, 0)

    # Old client cancel confirmation from 14:00 must also be rejected for 16:00
    old_cancel = SimpleNamespace(
        data=f"client_cancel:{b.id}:{old_ver}:confirm",
        from_user=SimpleNamespace(id=999000101),
        bot=SimpleNamespace(),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=999000101, type="private")),
    )
    await client_handler.cb_client_cancel_confirm(old_cancel)
    assert old_cancel.answer.await_args.kwargs.get("show_alert") is True
    await db_session.refresh(b)
    assert b.status == "confirmed"

    # Legacy unversioned confirm is also rejected
    legacy_cancel = SimpleNamespace(
        data=f"client_cancel:{b.id}:confirm",
        from_user=SimpleNamespace(id=999000101),
        bot=SimpleNamespace(),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=999000101, type="private")),
    )
    await client_handler.cb_client_cancel_confirm(legacy_cancel)
    assert legacy_cancel.answer.await_args.kwargs.get("show_alert") is True
    await db_session.refresh(b)
    assert b.status == "confirmed"


@pytest.mark.asyncio
async def test_unblock_cmd_shows_confirmation_and_identical_slot_gets_new_mutation_token(
    db_session, monkeypatch
):
    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(admin_catalog_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    target_date = get_salon_now().date() + timedelta(days=7)
    blk1 = await block_time_interval(
        db_session,
        master_id=1,
        block_date=target_date,
        start_time=time(10, 0),
        end_time=time(11, 0),
        reason="Перерыв",
    )
    reused_id = blk1.id
    token1 = build_block_fingerprint(blk1)

    await db_session.delete(blk1)
    await db_session.commit()

    blk2 = BlockedInterval(
        id=reused_id,
        master_id=1,
        booking_date=target_date,
        start_time=time(10, 0),
        end_time=time(11, 0),
        reason="Перерыв",
    )
    db_session.add(blk2)
    await db_session.commit()
    token2 = build_block_fingerprint(blk2)
    assert token1 != token2

    # /unblock_<id> prompts confirmation with current details instead of deleting immediately
    cmd_msg = SimpleNamespace(
        text=f"/unblock_{reused_id}",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
    )
    await admin_catalog_handler.handle_unblock_id_cmd(cmd_msg)
    assert await db_session.get(BlockedInterval, reused_id) is not None
    assert "Перерыв" in cmd_msg.answer.await_args.args[0]

    # Confirming with old token1 leaves blk2 untouched
    stale_confirm = SimpleNamespace(
        data=f"admin_unblock:{reused_id}:{token1}:confirm",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock()),
    )
    await admin_catalog_handler.cb_admin_unblock_item(stale_confirm)
    assert await db_session.get(BlockedInterval, reused_id) is not None


@pytest.mark.asyncio
async def test_price_and_manual_booking_fsm_guard_edit_failure_and_reply_mismatch(
    db_session, monkeypatch
):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.fsm.context import FSMContext
    from aiogram.methods import EditMessageText

    from core.catalog_service import get_service_by_id, update_service

    @asynccontextmanager
    async def session_ctx():
        yield db_session

    monkeypatch.setattr(admin_catalog_handler, "get_session", session_ctx)
    monkeypatch.setattr(manual_handler, "get_session", session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    storage = MemoryStorage()
    key = StorageKey(bot_id=1, chat_id=5568814893, user_id=5568814893)
    ctx = FSMContext(storage=storage, key=key)

    # First open price prompt for service 1 cleanly (prompt message_id=701)
    call_a = SimpleNamespace(
        data="admin_srv_price:1",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(message_id=701, edit_text=AsyncMock()),
    )
    await admin_catalog_handler.cb_service_price_prompt(call_a, ctx)
    assert (await ctx.get_data())["service_id"] == 1

    # Clicking price for service 2 when edit_text fails MUST NOT switch FSM to service 2
    call_b = SimpleNamespace(
        data="admin_srv_price:2",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(
            message_id=702,
            edit_text=AsyncMock(side_effect=TelegramBadRequest(method=EditMessageText(chat_id=1, message_id=702, text="x"), message="timeout")),
        ),
    )
    await admin_catalog_handler.cb_service_price_prompt(call_b, ctx)
    assert (await ctx.get_data())["service_id"] == 1
    assert call_b.answer.await_args.kwargs.get("show_alert") is True

    # Reply pointing to another message_id MUST NOT update price
    srv1_before = await get_service_by_id(db_session, 1)
    assert srv1_before is not None
    old_price = srv1_before.price
    reply_wrong = SimpleNamespace(
        from_user=SimpleNamespace(id=5568814893),
        text="9999",
        reply_to_message=SimpleNamespace(message_id=600),
        answer=AsyncMock(),
    )
    await admin_catalog_handler.handle_input_service_price(reply_wrong, ctx)
    await db_session.refresh(srv1_before)
    assert srv1_before.price == old_price

    # Telegram manual booking FSM rejects changed service price/duration before create_booking
    await ctx.clear()
    await update_service(db_session, service_id=1, price=2400, duration_minutes=60, admin_telegram_id=5568814893)
    target_date = get_salon_now().date() + timedelta(days=5)
    call_t = SimpleNamespace(
        data=f"admin_mb_t:1:1:{target_date.isoformat()}:1000",
        from_user=SimpleNamespace(id=5568814893),
        answer=AsyncMock(),
        message=SimpleNamespace(message_id=801, edit_text=AsyncMock()),
    )
    await manual_handler.cb_manual_book_time(call_t, ctx)

    # Admin updates service while step 5 prompt is waiting
    await update_service(db_session, service_id=1, price=4900, duration_minutes=120, admin_telegram_id=5568814893)
    msg_client = SimpleNamespace(
        from_user=SimpleNamespace(id=5568814893),
        text="Анна +79991112233",
        reply_to_message=None,
        bot=SimpleNamespace(),
        answer=AsyncMock(),
    )
    await manual_handler.handle_input_manual_client_info(msg_client, ctx)
    assert "стоимость услуги изменилась" in msg_client.answer.await_args.args[0].lower()
    assert "4 900" in msg_client.answer.await_args.args[0]
    await update_service(db_session, service_id=1, price=2400, duration_minutes=60, admin_telegram_id=5568814893)
