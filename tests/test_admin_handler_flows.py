"""Behavioral tests for admin menu, schedule navigation, services, and booking card handlers."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import CallbackQuery
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_salon_now, settings
from core.models import Booking, Service
from handlers import admin as admin_handler
from handlers import admin_blocks as blocks_handler
from handlers import admin_bookings as bookings_handler
from handlers import admin_manual_booking as manual_handler
from handlers import admin_services as services_handler
from tests.booking_helpers import create_booking

ADMIN_ID = 999000501
USER_ID = 999000102


class FakeState:
    def __init__(self, initial: dict[str, object] | None = None) -> None:
        self.cleared = False
        self.state: object = None
        self.data: dict[str, object] = dict(initial or {})

    async def clear(self) -> None:
        self.cleared = True
        self.state = None
        self.data.clear()

    async def set_state(self, value: object) -> None:
        self.state = value

    async def update_data(self, **kwargs: object) -> None:
        self.data.update(kwargs)

    async def get_data(self) -> dict[str, object]:
        return dict(self.data)


def _msg(
    user_id: int = ADMIN_ID,
    *,
    text: str = "",
    chat_type: str = "private",
    bot: object | None = None,
) -> SimpleNamespace:
    status_msg = SimpleNamespace(edit_text=AsyncMock())
    return SimpleNamespace(
        from_user=SimpleNamespace(id=user_id, username="admin_user"),
        chat=SimpleNamespace(type=chat_type),
        text=text,
        bot=bot,
        reply_to_message=None,
        answer=AsyncMock(return_value=status_msg),
    )


def _call(
    data: str,
    user_id: int = ADMIN_ID,
    *,
    chat_type: str = "private",
    bot: object | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=user_id, username="admin_user"),
        message=SimpleNamespace(
            chat=SimpleNamespace(type=chat_type),
            message_id=99,
            text="old",
            edit_text=AsyncMock(),
        ),
        bot=bot,
        answer=AsyncMock(),
    )


def _patch_sessions(monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession) -> None:
    @asynccontextmanager
    async def _fake_session():
        yield db_session

    for mod in (admin_handler, blocks_handler, bookings_handler, services_handler, manual_handler):
        monkeypatch.setattr(mod, "get_session", _fake_session)


@pytest.mark.asyncio
async def test_admin_menu_and_schedule_navigation(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_telegram_ids", [ADMIN_ID])
    _patch_sessions(monkeypatch, db_session)

    # Non-admin denied
    denied = _msg(user_id=USER_ID, text="/admin")
    await admin_handler.handle_cmd_admin(denied, FakeState())
    assert "ограничен" in denied.answer.await_args.args[0].lower()

    # Admin command and callback menu
    admin_msg = _msg(text="/admin")
    st = FakeState()
    await admin_handler.handle_cmd_admin(admin_msg, st)
    assert st.cleared is True
    admin_msg.answer.assert_awaited_once()

    menu_call = _call("admin:menu")
    await admin_handler.cb_admin_menu(menu_call, FakeState())
    menu_call.message.edit_text.assert_awaited_once()

    # Schedule command and day switches
    sched_msg = _msg(text="/schedule")
    await admin_handler.handle_cmd_schedule(sched_msg, FakeState())
    sched_msg.answer.assert_awaited_once()

    today_str = get_salon_now().date().isoformat()
    for cb_data, fn in (
        ("admin:schedule_today", admin_handler.cb_schedule_today),
        ("admin:schedule_tomorrow", admin_handler.cb_schedule_tomorrow),
        (f"admin:schedule_date:{today_str}", admin_handler.cb_schedule_date),
        ("admin:schedule_date:bad-date", admin_handler.cb_schedule_date),
    ):
        c = _call(cb_data)
        await fn(c, FakeState())
        c.message.edit_text.assert_awaited_once()

    # Non-private chat blocked
    grp = _call("admin:schedule_today", chat_type="group")
    await admin_handler.cb_schedule_today(grp, FakeState())
    assert grp.answer.await_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_admin_services_list_card_toggle_and_price_update(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_telegram_ids", [ADMIN_ID])
    _patch_sessions(monkeypatch, db_session)

    # Non-admin rejected (use message-style denial for SimpleNamespace; spec tested below)
    denied = _msg(user_id=USER_ID, text="/services_admin")
    await services_handler.handle_services_admin(denied, FakeState())
    assert "ограничен" in denied.answer.await_args.args[0].lower()

    # List command + callback
    list_msg = _msg(text="/services_admin")
    await services_handler.handle_services_admin(list_msg, FakeState())
    list_msg.answer.assert_awaited_once()

    list_call = MagicMock(spec=CallbackQuery)
    list_call.data = "admin:services:0"
    list_call.from_user = SimpleNamespace(id=ADMIN_ID, username="admin_user")
    list_call.message = SimpleNamespace(chat=SimpleNamespace(type="private"), message_id=99, text="old", edit_text=AsyncMock())
    list_call.answer = AsyncMock()
    await services_handler.handle_services_admin(list_call, FakeState())
    list_call.message.edit_text.assert_awaited_once()

    # Service card (valid and missing)
    card_call = _call("admin_srv:1")
    await services_handler.cb_service_card(card_call, FakeState())
    card_call.message.edit_text.assert_awaited_once()

    missing_call = _call("admin_srv:99999")
    await services_handler.cb_service_card(missing_call, FakeState())
    assert missing_call.answer.await_args.kwargs.get("show_alert") is True

    # Toggle off then back on, plus legacy button without target state
    legacy_toggle = _call("admin_srv_toggle:1")
    await services_handler.cb_service_toggle(legacy_toggle)
    assert "устарела" in legacy_toggle.answer.await_args.args[0].lower()

    off_toggle = _call("admin_srv_toggle:1:0")
    await services_handler.cb_service_toggle(off_toggle)
    srv = await db_session.get(Service, 1)
    assert srv is not None and srv.is_active is False

    on_toggle = _call("admin_srv_toggle:1:1")
    await services_handler.cb_service_toggle(on_toggle)
    await db_session.refresh(srv)
    assert srv.is_active is True

    # Price prompt + invalid input + valid update
    price_state = FakeState()
    prompt_call = _call("admin_srv_price:1")
    await services_handler.cb_service_price_prompt(prompt_call, price_state)
    assert price_state.data["service_id"] == 1

    bad_price_msg = _msg(text="-100")
    await services_handler.handle_input_service_price(bad_price_msg, price_state)
    assert "положительное" in bad_price_msg.answer.await_args.args[0].lower()

    good_price_msg = _msg(text="3450,50")
    await services_handler.handle_input_service_price(good_price_msg, price_state)
    await db_session.refresh(srv)
    assert float(srv.price) == 3450.5
    assert price_state.cleared is True


@pytest.mark.asyncio
async def test_admin_booking_card_command_and_confirm_flow(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_telegram_ids", [ADMIN_ID])
    _patch_sessions(monkeypatch, db_session)
    target_date = get_salon_now().date() + timedelta(days=3)
    booking = (
        await create_booking(
            db_session, USER_ID, "Client Card", "+79990005566", 1, 2, target_date, time(15, 0)
        )
    ).booking

    # /booking_<id> command (valid, missing, non-admin)
    denied = _msg(user_id=USER_ID, text=f"/booking_{booking.id}")
    await bookings_handler.handle_booking_id_cmd(denied, FakeState())
    assert "ограничен" in denied.answer.await_args.args[0].lower()

    missing = _msg(text="/booking_999999")
    await bookings_handler.handle_booking_id_cmd(missing, FakeState())
    assert "не найдена" in missing.answer.await_args.args[0].lower()

    show_cmd = _msg(text=f"/booking_{booking.id}")
    await bookings_handler.handle_booking_id_cmd(show_cmd, FakeState())
    show_cmd.answer.assert_awaited_once()

    # admin_card callback + admin_confirm callback
    card_call = _call(f"admin_card:{booking.id}:today")
    await bookings_handler.cb_admin_card(card_call)
    card_call.message.edit_text.assert_awaited_once()

    confirm_call = _call(f"admin_confirm:{booking.id}:today")
    await bookings_handler.cb_admin_confirm(confirm_call)
    refreshed = await db_session.get(Booking, booking.id)
    assert refreshed is not None and refreshed.status == "confirmed"


@pytest.mark.asyncio
async def test_admin_manual_booking_wizard_steps_and_submit(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_telegram_ids", [ADMIN_ID])
    _patch_sessions(monkeypatch, db_session)
    target_date = get_salon_now().date() + timedelta(days=4)

    # Step 1 -> 2 -> 3 -> 4 -> 5
    st = FakeState()
    start_msg = _msg(text="/manual_book")
    await manual_handler.handle_manual_book_start(start_msg, st)
    start_msg.answer.assert_awaited_once()

    m_call = _call("admin_mb_m:1")
    await manual_handler.cb_manual_book_master(m_call)
    m_call.message.edit_text.assert_awaited_once()

    s_call = _call("admin_mb_s:1:2:0")
    await manual_handler.cb_manual_book_service(s_call)
    s_call.message.edit_text.assert_awaited_once()

    d_call = _call(f"admin_mb_d:1:2:{target_date.isoformat()}")
    await manual_handler.cb_manual_book_date(d_call)
    d_call.message.edit_text.assert_awaited_once()

    t_call = _call(f"admin_mb_t:1:2:{target_date.isoformat()}:1200")
    await manual_handler.cb_manual_book_time(t_call, st)
    assert st.data["time"] == "12:00"

    # Invalid phone rejected without clearing state
    st.cleared = False
    bad_phone = _msg(text="Анна 12")
    await manual_handler.handle_input_manual_client_info(bad_phone, st)
    assert st.cleared is False

    # Valid contact creates confirmed booking in DB
    good_contact = _msg(text="Анна +79991234567")
    await manual_handler.handle_input_manual_client_info(good_contact, st)
    assert st.cleared is True
    assert "подтверждена" in good_contact.answer.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_admin_blocks_prompt_apply_command_and_unblock_list(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_telegram_ids", [ADMIN_ID])
    _patch_sessions(monkeypatch, db_session)
    target_date = get_salon_now().date() + timedelta(days=3)

    # Non-admin denied on prompt and /block
    denied = _call("admin:block_prompt", user_id=USER_ID)
    await blocks_handler.cb_block_prompt(denied, FakeState())
    assert denied.answer.await_args.kwargs.get("show_alert") is True

    denied_cmd = _msg(user_id=USER_ID, text=f"/block 1 {target_date.isoformat()} 13:00 14:00 Обед")
    await blocks_handler.handle_cmd_block(denied_cmd, FakeState())
    assert "ограничен" in denied_cmd.answer.await_args.args[0].lower()

    # Wizard flow: prompt -> master -> date -> apply
    st = FakeState()
    p_call = _call("admin:block_prompt")
    await blocks_handler.cb_block_prompt(p_call, st)
    p_call.message.edit_text.assert_awaited_once()

    m_call = _call("admin_blk_m:1")
    await blocks_handler.cb_block_choose_master(m_call)
    m_call.message.edit_text.assert_awaited_once()

    d_call = _call(f"admin_blk_d:1:{target_date.isoformat()}")
    await blocks_handler.cb_block_choose_date(d_call)
    d_call.message.edit_text.assert_awaited_once()

    set_call = _call(f"admin_blk_set:1:{target_date.isoformat()}:1300:1400:lunch")
    await blocks_handler.cb_block_apply(set_call)
    set_call.message.edit_text.assert_awaited_once()

    # /block command usage error and valid creation
    bad_cmd = _msg(text="/block 1")
    await blocks_handler.handle_cmd_block(bad_cmd, FakeState())
    assert "формат" in bad_cmd.answer.await_args.args[0].lower()

    ok_cmd = _msg(text=f"/block 1 {target_date.isoformat()} 15:00 16:00 Перерыв")
    await blocks_handler.handle_cmd_block(ok_cmd, FakeState())
    assert "заблокирован" in ok_cmd.answer.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_admin_blocks_unblock_lifecycle_and_callback_validation(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import select

    from core.models import BlockedInterval, build_block_fingerprint

    monkeypatch.setattr(settings, "admin_telegram_ids", [ADMIN_ID])
    _patch_sessions(monkeypatch, db_session)
    target_date = get_salon_now().date() + timedelta(days=3)

    # Empty unblock list via message and callback
    empty_msg = _msg(text="/unblock")
    await blocks_handler.handle_unblock_list(empty_msg, FakeState())
    assert "не найдено" in empty_msg.answer.await_args.args[0].lower()

    denied_unblock = _msg(user_id=USER_ID, text="/unblock")
    await blocks_handler.handle_unblock_list(denied_unblock, FakeState())
    assert "ограничен" in denied_unblock.answer.await_args.args[0].lower()

    # Non-admin & malformed callback guards on block wizard
    for bad_call, fn in (
        (_call("admin_blk_m:1", user_id=USER_ID), blocks_handler.cb_block_choose_master),
        (_call("admin_blk_m:bad"), blocks_handler.cb_block_choose_master),
        (_call(f"admin_blk_d:1:{target_date.isoformat()}", user_id=USER_ID), blocks_handler.cb_block_choose_date),
        (_call("admin_blk_d:bad"), blocks_handler.cb_block_choose_date),
        (_call("admin_blk_d:1:not-a-date"), blocks_handler.cb_block_choose_date),
        (_call(f"admin_blk_set:1:{target_date.isoformat()}:1300:1400:lunch", user_id=USER_ID), blocks_handler.cb_block_apply),
        (_call("admin_blk_set:bad"), blocks_handler.cb_block_apply),
        (_call("admin_blk_set:1:bad-date:1300:1400:lunch"), blocks_handler.cb_block_apply),
    ):
        await fn(bad_call)
        assert bad_call.answer.await_args.kwargs.get("show_alert") is True

    # Create a real block and exercise /unblock, /unblock_<id>, prompt, stale token, confirm
    create_cmd = _msg(text=f"/block 1 {target_date.isoformat()} 16:00 17:00 Обед")
    await blocks_handler.handle_cmd_block(create_cmd, FakeState())
    interval = (
        await db_session.execute(
            select(BlockedInterval).where(BlockedInterval.booking_date == target_date)
        )
    ).scalar_one()
    token = build_block_fingerprint(interval)

    list_call = MagicMock(spec=CallbackQuery)
    list_call.data = "admin:unblock_list"
    list_call.from_user = SimpleNamespace(id=ADMIN_ID, username="admin_user")
    list_call.message = SimpleNamespace(chat=SimpleNamespace(type="private"), message_id=99, text="old", edit_text=AsyncMock())
    list_call.answer = AsyncMock()
    await blocks_handler.handle_unblock_list(list_call, FakeState())
    list_call.message.edit_text.assert_awaited_once()

    # /unblock_<id> denied, missing, and valid
    await blocks_handler.handle_unblock_id_cmd(_msg(user_id=USER_ID, text=f"/unblock_{interval.id}"), FakeState())
    missing_cmd = _msg(text="/unblock_999999")
    await blocks_handler.handle_unblock_id_cmd(missing_cmd, FakeState())
    assert "не найден" in missing_cmd.answer.await_args.args[0].lower()

    id_cmd = _msg(text=f"/unblock_{interval.id}")
    await blocks_handler.handle_unblock_id_cmd(id_cmd, FakeState())
    id_cmd.answer.assert_awaited_once()

    # Prompt: stale token refreshes list, valid token asks confirmation
    stale_prompt = _call(f"admin_unblock:{interval.id}:000000000000")
    await blocks_handler.cb_admin_unblock_prompt(stale_prompt)
    assert "устарел" in stale_prompt.answer.await_args.args[0].lower()

    ok_prompt = _call(f"admin_unblock:{interval.id}:{token}")
    await blocks_handler.cb_admin_unblock_prompt(ok_prompt)
    ok_prompt.message.edit_text.assert_awaited_once()

    # Confirm: legacy without token rejected, stale token rejected, valid token removes block
    legacy_confirm = _call(f"admin_unblock:{interval.id}:confirm")
    await blocks_handler.cb_admin_unblock_item(legacy_confirm)
    assert "устарела" in legacy_confirm.answer.await_args.args[0].lower()

    stale_confirm = _call(f"admin_unblock:{interval.id}:000000000000:confirm")
    await blocks_handler.cb_admin_unblock_item(stale_confirm)
    assert stale_confirm.answer.await_args.kwargs.get("show_alert") is True

    ok_confirm = _call(f"admin_unblock:{interval.id}:{token}:confirm")
    await blocks_handler.cb_admin_unblock_item(ok_confirm)
    assert await db_session.get(BlockedInterval, interval.id) is None


@pytest.mark.asyncio
async def test_admin_booking_reassign_cancel_and_complete_callbacks(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_telegram_ids", [ADMIN_ID])
    _patch_sessions(monkeypatch, db_session)
    now_salon = get_salon_now()
    future_date = now_salon.date() + timedelta(days=3)
    past_date = now_salon.date() - timedelta(days=2)

    b_reassign = (
        await create_booking(db_session, USER_ID, "Reassign Me", "+79990001122", 1, 2, future_date, time(11, 0))
    ).booking
    b_cancel = (
        await create_booking(db_session, USER_ID, "Cancel Me", "+79990001122", 1, 2, future_date, time(13, 0))
    ).booking
    b_past = Booking(
        client_user_id=b_cancel.client_user_id,
        master_id=1,
        service_id=2,
        booking_date=past_date,
        start_time=time(11, 0),
        end_time=time(12, 0),
        price=1500.0,
        status="confirmed",
        client_name="Past Visit",
        client_phone="+79990001122",
    )
    db_session.add(b_past)
    await db_session.commit()
    await db_session.refresh(b_past)
    past_id = b_past.id

    # Reassign select + assign guards + valid assign to master 2
    sel_call = _call(f"admin_reassign:{b_reassign.id}:today")
    await bookings_handler.cb_admin_reassign_select(sel_call)
    sel_call.message.edit_text.assert_awaited_once()

    denied_assign = _call(f"admin_assign:{b_reassign.id}:2:today", user_id=USER_ID)
    await bookings_handler.cb_admin_assign(denied_assign)
    assert denied_assign.answer.await_args.kwargs.get("show_alert") is True

    bad_assign = _call("admin_assign:abc:def:today")
    await bookings_handler.cb_admin_assign(bad_assign)
    assert bad_assign.answer.await_args.kwargs.get("show_alert") is True

    ok_assign = _call(f"admin_assign:{b_reassign.id}:2:today")
    await bookings_handler.cb_admin_assign(ok_assign)
    await db_session.refresh(b_reassign)
    assert b_reassign.master_id == 2
    assert b_reassign.status == "confirmed"

    # Cancel prompt + confirm
    cancel_prompt = _call(f"admin_cancel:{b_cancel.id}:today")
    await bookings_handler.cb_admin_cancel_prompt(cancel_prompt)
    cancel_prompt.message.edit_text.assert_awaited_once()

    cancel_confirm = _call(f"admin_cancel:{b_cancel.id}:today:confirm")
    await bookings_handler.cb_admin_cancel(cancel_confirm)
    await db_session.refresh(b_cancel)
    assert b_cancel.status == "cancelled_by_admin"

    # Complete past confirmed visit + reject future visit
    complete_future = _call(f"admin_complete:{b_reassign.id}:today")
    await bookings_handler.cb_admin_complete(complete_future)
    assert complete_future.answer.await_args.kwargs.get("show_alert") is True

    complete_past = _call(f"admin_complete:{past_id}:today")
    await bookings_handler.cb_admin_complete(complete_past)
    await db_session.refresh(b_past)
    assert b_past.status == "completed"


@pytest.mark.asyncio
async def test_admin_manual_booking_guards_and_empty_slots(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_telegram_ids", [ADMIN_ID])
    _patch_sessions(monkeypatch, db_session)
    target_date = get_salon_now().date() + timedelta(days=4)

    # Non-admin denied on command + callbacks
    denied_msg = _msg(user_id=USER_ID, text="/manual_book")
    await manual_handler.handle_manual_book_start(denied_msg, FakeState())
    assert "ограничен" in denied_msg.answer.await_args.args[0].lower()

    for bad_call, fn, has_state in (
        (_call("admin_mb_m:1", user_id=USER_ID), manual_handler.cb_manual_book_master, False),
        (_call("admin_mb_m:bad"), manual_handler.cb_manual_book_master, False),
        (_call("admin_mb_s:1:2:0", user_id=USER_ID), manual_handler.cb_manual_book_service, False),
        (_call("admin_mb_s:bad"), manual_handler.cb_manual_book_service, False),
        (_call(f"admin_mb_d:1:2:{target_date.isoformat()}", user_id=USER_ID), manual_handler.cb_manual_book_date, False),
        (_call("admin_mb_d:1:2:bad-date"), manual_handler.cb_manual_book_date, False),
        (_call(f"admin_mb_t:1:2:{target_date.isoformat()}:1200", user_id=USER_ID), manual_handler.cb_manual_book_time, True),
        (_call("admin_mb_t:1:2:bad-date:1200"), manual_handler.cb_manual_book_time, True),
        (_call(f"admin_mb_t:1:99999:{target_date.isoformat()}:1200"), manual_handler.cb_manual_book_time, True),
    ):
        await (fn(bad_call, FakeState()) if has_state else fn(bad_call))
        assert bad_call.answer.await_args.kwargs.get("show_alert") is True

    # Empty slots branch shows retry keyboard
    monkeypatch.setattr(manual_handler, "get_available_slots", AsyncMock(return_value=[]))
    empty_call = _call(f"admin_mb_d:1:2:{target_date.isoformat()}")
    await manual_handler.cb_manual_book_date(empty_call)
    assert "нет свободных окон" in empty_call.message.edit_text.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_admin_bind_decline_checks_already_bound_and_cmd_block_rejects_bad_time(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.models import Master
    from handlers import admin as admin_handler
    from handlers import admin_blocks as blocks_handler
    from handlers import admin_manual_booking as manual_handler

    monkeypatch.setattr(settings, "admin_telegram_ids", [ADMIN_ID])
    _patch_sessions(monkeypatch, db_session)

    m1 = await db_session.get(Master, 1)
    assert m1 is not None
    m1.telegram_id = 777555
    await db_session.commit()

    stale_decline = _call(f"admin_mbind:{m1.id}:777999:decline")
    await admin_handler.cb_admin_master_bind_decision(stale_decline)
    assert "устарела" in stale_decline.message.edit_text.await_args.args[0].lower()
    assert stale_decline.answer.await_args.kwargs.get("show_alert") is True

    # /block with missing colon returns format error instead of IndexError traceback
    bad_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=ADMIN_ID),
        text="/block 1 2026-11-01 13 14 Обед",
        answer=AsyncMock(),
    )
    await blocks_handler.handle_cmd_block(bad_msg, FakeState())
    assert bad_msg.answer.await_count == 1
    assert "не удалось" in bad_msg.answer.await_args.args[0].lower() or "формат" in bad_msg.answer.await_args.args[0].lower()

    # Manual booking rejects garbage phone characters like "+7abc9991234567"
    bad_phone_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=ADMIN_ID),
        text="Анна +7abc9991234567",
        reply_to_message=None,
        answer=AsyncMock(),
    )
    await manual_handler.handle_input_manual_client_info(bad_phone_msg, FakeState())
    assert "телефон" in bad_phone_msg.answer.await_args.args[0].lower()

    # Post-commit notification error still confirms the created manual booking to admin
    async def _boom_notify(*_args, **_kwargs):
        raise RuntimeError("telegram boom")

    monkeypatch.setattr(manual_handler, "_send_manual_booking_confirmation", _boom_notify)
    ok_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=ADMIN_ID),
        text="Елена +79991112233",
        answer=AsyncMock(),
    )
    target_d = get_salon_now().date() + timedelta(days=4)
    await manual_handler._submit_manual_booking(
        ok_msg,
        FakeState(),
        admin_user_id=ADMIN_ID,
        name="Елена",
        clean_phone="+79991112233",
        master_id=1,
        service_id=1,
        b_date=target_d,
        b_time=time(14, 0),
        expected_price=None,
        expected_duration_minutes=None,
    )
    assert "создана" in ok_msg.answer.await_args.args[0].lower()

