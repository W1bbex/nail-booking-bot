from contextlib import asynccontextmanager
from datetime import time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy import select

from core.config import get_salon_now, settings
from core.models import BlockedInterval, Master, build_block_fingerprint
from core.schedule_service import block_time_interval
from handlers import admin_blocks as admin_blocks_handler
from handlers import admin_catalog as admin_catalog_handler
from handlers import admin_manual_booking as manual_handler
from handlers import admin_services as admin_services_handler
from handlers import client as client_handler
from handlers import master as master_handler
from tests.booking_helpers import create_booking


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
    monkeypatch.setattr("core.master_actions_service.get_salon_now", lambda: after_end)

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
    monkeypatch.setattr(admin_blocks_handler, "get_session", session_ctx)
    monkeypatch.setattr(admin_services_handler, "get_session", session_ctx)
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
    monkeypatch.setattr(admin_blocks_handler, "get_session", session_ctx)
    monkeypatch.setattr(admin_services_handler, "get_session", session_ctx)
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
    monkeypatch.setattr(admin_blocks_handler, "get_session", session_ctx)
    monkeypatch.setattr(admin_services_handler, "get_session", session_ctx)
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
    from core.booking_reassign_service import admin_reassign_booking
    from core.master_actions_service import decline_booking_by_master
    from core.models import build_booking_version_token
    from tests.booking_helpers import client_reassign_booking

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
    monkeypatch.setattr(admin_blocks_handler, "get_session", session_ctx)
    monkeypatch.setattr(admin_services_handler, "get_session", session_ctx)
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
    monkeypatch.setattr(admin_blocks_handler, "get_session", session_ctx)
    monkeypatch.setattr(admin_services_handler, "get_session", session_ctx)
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
