"""Behavioral tests for client Telegram bot commands and callback flows."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_salon_now, settings
from core.models import Booking, Master, build_booking_version_token
from handlers import client as client_handler
from tests.booking_helpers import create_booking


class FakeFSMState:
    def __init__(self) -> None:
        self.cleared = False
        self.data: dict[str, object] = {}

    async def clear(self) -> None:
        self.cleared = True
        self.data.clear()

    async def get_data(self) -> dict[str, object]:
        return dict(self.data)


def _make_message(
    user_id: int = 999000101,
    *,
    text: str = "/start",
    username: str | None = "client_user",
    chat_type: str = "private",
    bot: object | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        from_user=SimpleNamespace(id=user_id, username=username),
        chat=SimpleNamespace(type=chat_type),
        text=text,
        bot=bot,
        answer=AsyncMock(),
    )


def _make_call(
    data: str,
    user_id: int = 999000101,
    *,
    username: str | None = "client_user",
    chat_type: str = "private",
    bot: object | None = None,
) -> SimpleNamespace:
    message = SimpleNamespace(
        chat=SimpleNamespace(type=chat_type),
        message_id=42,
        text="old",
        edit_text=AsyncMock(),
    )
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=user_id, username=username),
        message=message,
        bot=bot,
        answer=AsyncMock(),
    )


def _patch_session(monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession) -> None:
    @asynccontextmanager
    async def _fake_get_session():
        yield db_session

    monkeypatch.setattr(client_handler, "get_session", _fake_get_session)


@pytest.mark.asyncio
async def test_client_commands_render_menus_and_clear_state(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_session(monkeypatch, db_session)
    monkeypatch.setattr(settings, "admin_telegram_ids", [999000500])

    for handler_fn in (
        client_handler.handle_cmd_book,
        client_handler.handle_cmd_bookings,
        client_handler.handle_cmd_services,
        client_handler.handle_cmd_about,
        client_handler.handle_cmd_contact,
    ):
        state = FakeFSMState()
        msg = _make_message()
        await handler_fn(msg, state)
        assert state.cleared is True
        msg.answer.assert_awaited_once()
        assert msg.answer.await_args.kwargs.get("parse_mode") == "HTML"

    # Group chats are ignored for personal bookings command
    group_msg = _make_message(chat_type="group")
    await client_handler.handle_cmd_bookings(group_msg, FakeFSMState())
    group_msg.answer.assert_not_awaited()

    # Admin who is also a bound master sees combined start dashboard
    master = (await db_session.execute(select(Master).order_by(Master.id))).scalars().first()
    assert master is not None
    master.telegram_id = 999000500
    await db_session.commit()

    admin_msg = _make_message(user_id=999000500, text="/start")
    admin_state = FakeFSMState()
    await client_handler.handle_start(admin_msg, admin_state)
    assert admin_state.cleared is True
    assert admin_msg.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_client_navigation_callbacks(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_session(monkeypatch, db_session)

    for data, fn in (
        ("nav:main", client_handler.cb_main_menu),
        ("nav:my_bookings", client_handler.cb_my_bookings),
        ("nav:services", client_handler.cb_services),
        ("nav:about", client_handler.cb_about),
        ("nav:contact", client_handler.cb_contact),
    ):
        state = FakeFSMState()
        call = _make_call(data)
        await fn(call, state)
        assert state.cleared is True
        call.message.edit_text.assert_awaited_once()
        call.answer.assert_awaited_once()

    # Non-private chat blocked for nav:my_bookings
    group_call = _make_call("nav:my_bookings", chat_type="supergroup")
    await client_handler.cb_my_bookings(group_call, FakeFSMState())
    group_call.answer.assert_awaited_once()
    assert group_call.answer.await_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_client_cancel_prompt_and_confirm_flows(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_session(monkeypatch, db_session)
    target_date = get_salon_now().date() + timedelta(days=3)
    booking = (
        await create_booking(
            db_session, 999000101, "Client A", "+79990001122", 1, 2, target_date, time(12, 0)
        )
    ).booking
    version = build_booking_version_token(booking)

    # Not found / wrong user / stale version guards
    missing_call = _make_call(f"client_cancel:999999:{version}")
    await client_handler.cb_client_cancel(missing_call)
    assert "не найдена" in missing_call.answer.await_args.args[0].lower()

    stranger_call = _make_call(f"client_cancel:{booking.id}:{version}", user_id=999000999)
    await client_handler.cb_client_cancel(stranger_call)
    assert stranger_call.answer.await_args.kwargs.get("show_alert") is True

    stale_call = _make_call(f"client_cancel:{booking.id}:deadbeef00")
    await client_handler.cb_client_cancel(stale_call)
    assert "изменились" in stale_call.answer.await_args.args[0].lower()

    # Valid prompt opens confirmation keyboard
    prompt_call = _make_call(f"client_cancel:{booking.id}:{version}")
    await client_handler.cb_client_cancel(prompt_call)
    prompt_call.message.edit_text.assert_awaited_once()
    assert f"#{booking.id}" in prompt_call.message.edit_text.await_args.args[0]

    # Legacy confirm button without version token is rejected
    legacy_confirm = _make_call(f"client_cancel:{booking.id}:confirm")
    await client_handler.cb_client_cancel_confirm(legacy_confirm)
    assert "устарела" in legacy_confirm.answer.await_args.args[0].lower()

    # Valid confirm cancels booking in DB and notifies
    fake_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=77)),
        edit_message_text=AsyncMock(),
    )
    confirm_call = _make_call(f"client_cancel:{booking.id}:{version}:confirm", bot=fake_bot)
    await client_handler.cb_client_cancel_confirm(confirm_call)
    refreshed = await db_session.get(Booking, booking.id)
    assert refreshed is not None and refreshed.status == "cancelled_by_client"
    confirm_call.message.edit_text.assert_awaited_once()

    # Repeat confirm reports already cancelled cleanly
    repeat_call = _make_call(f"client_cancel:{booking.id}:{version}:confirm")
    await client_handler.cb_client_cancel_confirm(repeat_call)
    assert "уже" in repeat_call.answer.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_client_accept_any_callback_transitions_booking(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_session(monkeypatch, db_session)
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    target_date = get_salon_now().date() + timedelta(days=4)
    booking = (
        await create_booking(
            db_session, 999000101, "Client Any", "+79990003344", masters[0].id, 2, target_date, time(13, 0)
        )
    ).booking
    booking.status = "awaiting_client_choice"
    booking.declined_master_ids = str(masters[0].id)
    booking.client_reassign_deadline = get_salon_now() + timedelta(minutes=20)
    await db_session.commit()

    bad_call = _make_call("client_accept_any:notanint")
    await client_handler.cb_client_accept_any(bad_call)
    assert bad_call.answer.await_args.kwargs.get("show_alert") is True

    fake_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=88)),
        edit_message_text=AsyncMock(),
    )
    ok_call = _make_call(f"client_accept_any:{booking.id}", bot=fake_bot)
    await client_handler.cb_client_accept_any(ok_call)
    refreshed = await db_session.get(Booking, booking.id)
    assert refreshed is not None and refreshed.status == "pending"
    assert refreshed.is_any_master is True
    ok_call.message.edit_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_client_accept_any_escapes_stale_message_and_start_dedups_admin_bind_alerts(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.booking_service import MasterActionResult

    _patch_session(monkeypatch, db_session)

    async def _stale_html(*_args, **_kwargs):
        return MasterActionResult(ok=False, message="<script>alert(1)</script>", stale_card=True)

    monkeypatch.setattr(client_handler, "client_accept_any_master", _stale_html)
    stale_call = _make_call("client_accept_any:99")
    await client_handler.cb_client_accept_any(stale_call)
    edited_text = stale_call.message.edit_text.await_args.args[0]
    assert "<script>" not in edited_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in edited_text

    # Repeated /start by matching unbound username triggers notify_admins only once within cooldown
    client_handler._master_bind_notify_timestamps.clear()
    m1 = await db_session.get(Master, 1)
    assert m1 is not None
    m1.telegram_id = None
    m1.telegram_username = "candidate_user"
    await db_session.commit()
    notify_mock = AsyncMock()
    monkeypatch.setattr(client_handler, "notify_admins", notify_mock)
    fake_bot = SimpleNamespace()
    await client_handler._build_start_text(888111, "candidate_user", bot=fake_bot)
    await client_handler._build_start_text(888111, "candidate_user", bot=fake_bot)
    assert notify_mock.await_count == 1

