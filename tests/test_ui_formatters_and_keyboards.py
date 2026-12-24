"""Behavioral tests for Telegram UI formatters, dashboards, keyboards, and safe editing."""

from __future__ import annotations

from datetime import date, time, timedelta

import pytest


def test_keyboard_urls_have_explicit_tabs():
    from ui.keyboards import admin_main_keyboard, client_main_keyboard

    client_kb = client_main_keyboard(is_admin=True)
    hero_btn = client_kb.inline_keyboard[0][0]
    assert hero_btn.text == "Открыть кабинет"
    assert hero_btn.web_app is not None
    assert "/miniapp/" in hero_btn.web_app.url

    # Ensure duplicate "Панель администратора (Mini App)" button is removed from main menu
    admin_miniapp_btns = [b for row in client_kb.inline_keyboard for b in row if "Mini App" in (b.text or "")]
    assert len(admin_miniapp_btns) == 0

    admin_kb = admin_main_keyboard()
    admin_ma_btn = admin_kb.inline_keyboard[0][0]
    assert admin_ma_btn.web_app is not None
    assert "?tab=admin" in admin_ma_btn.web_app.url


def test_contact_dashboard_omits_empty_landmark_and_no_duplicate_phone():
    from core.config import settings
    from ui.dashboards import contact_dashboard

    orig_salon = dict(settings.salon)
    try:
        settings.salon["landmark"] = ""
        settings.salon["contact_telegram"] = ""
        settings.salon["admin_contact"] = ""
        settings.salon["phone"] = "+7 (999) 999-99-99"

        text = contact_dashboard()
        assert "Ориентир:" not in text
        assert "Telegram / WhatsApp:" not in text
        assert text.count("+7 (999) 999-99-99") == 1
    finally:
        settings.salon.clear()
        settings.salon.update(orig_salon)


@pytest.mark.asyncio
async def test_negative_synthetic_tg_id_does_not_generate_invalid_button_url():
    from core.models import Booking, User
    from ui.dashboards import admin_booking_card
    from ui.keyboards import admin_booking_keyboard, admin_notification_keyboard

    # 1. Keyboard checks
    kb_admin = admin_booking_keyboard(1, "pending", client_telegram_id=-123456)
    for row in kb_admin.inline_keyboard:
        for btn in row:
            if btn.url:
                assert not btn.url.startswith("tg://user?id=-")

    kb_notify = admin_notification_keyboard(1, client_telegram_id=-123456)
    for row in kb_notify.inline_keyboard:
        for btn in row:
            if btn.url:
                assert not btn.url.startswith("tg://user?id=-")

    # 2. Dashboard check
    fake_user = User(id=999, telegram_id=-123456, full_name="Тест Без ТГ", phone="+79991112233")
    fake_booking = Booking(
        id=999,
        client_user=fake_user,
        booking_date=date.today(),
        start_time=time(12, 0),
        end_time=time(13, 0),
        status="pending",
    )
    card_text = admin_booking_card(fake_booking)
    assert "tg://user?id=-" not in card_text
    assert "Не привязан" in card_text


def test_admin_schedule_dashboard_counts_only_active_visits():
    from types import SimpleNamespace

    from ui.dashboards import admin_schedule_dashboard

    target_date = date.today() + timedelta(days=1)

    def _fake_booking(idx: int, status: str, start_h: int) -> SimpleNamespace:
        return SimpleNamespace(
            id=idx,
            status=status,
            start_time=time(start_h, 0),
            end_time=time(start_h + 1, 0),
            price=2000.0,
            client_name=f"Клиент {idx}",
            client_phone="+79991112233",
            comment=None,
            master=SimpleNamespace(full_name="Анна Смирнова"),
            service=SimpleNamespace(name="Маникюр", price=2000.0),
        )

    bookings = [
        _fake_booking(1, "pending", 10),
        _fake_booking(2, "confirmed", 12),
        _fake_booking(3, "completed", 14),
        _fake_booking(4, "cancelled_by_client", 16),
    ]
    rendered = admin_schedule_dashboard(bookings, target_date)
    assert "Активных визитов: 2" in rendered
    assert "Завершено и оплачено: 1" in rendered


@pytest.mark.asyncio
async def test_safe_edit_text_ignores_harmless_and_logs_unexpected_errors(caplog):
    from unittest.mock import AsyncMock, MagicMock

    from aiogram.exceptions import TelegramBadRequest

    from handlers.telegram_utils import safe_edit_text

    msg_ok = MagicMock()
    msg_ok.edit_text = AsyncMock()
    assert await safe_edit_text(msg_ok, "<b>ok</b>") is True

    msg_not_modified = MagicMock()
    msg_not_modified.edit_text = AsyncMock(
        side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: message is not modified")
    )
    with caplog.at_level("WARNING"):
        assert await safe_edit_text(msg_not_modified, "<b>same</b>") is False
    assert caplog.records == []

    msg_crash = MagicMock()
    msg_crash.edit_text = AsyncMock(side_effect=RuntimeError("network glitch"))
    with caplog.at_level("WARNING"):
        assert await safe_edit_text(msg_crash, "<b>fail</b>") is False
    assert any("network glitch" in rec.message for rec in caplog.records)


def test_clip_text_and_clamp_telegram_html_keep_valid_html_within_4096():
    from datetime import date
    from types import SimpleNamespace
    from xml.etree import ElementTree

    from ui.dashboards import admin_booking_card
    from ui.formatters import clamp_telegram_html, clip_text

    assert clip_text("Короткий", 20) == "Короткий"
    assert clip_text("Длинный текст", 8) == "Длинный…"

    raw_heavy = "<b>" + ("&<>" * 1500) + "</b>"
    clamped = clamp_telegram_html(raw_heavy, limit=4096)
    assert len(clamped) <= 4096
    ElementTree.fromstring(f"<root>{clamped}</root>")

    huge_booking = SimpleNamespace(
        id=42,
        status="pending",
        booking_date=date(2026, 12, 20),
        start_time=time(10, 0),
        end_time=time(11, 0),
        price=2500,
        master=SimpleNamespace(full_name="Анна " * 40),
        service=SimpleNamespace(name="Маникюр & уход " * 30, duration_minutes=60, price=2500),
        client_name="Клиент " * 50,
        client_phone="+79990001122",
        client_user=SimpleNamespace(telegram_id=123456),
        comment=("Очень длинный <тег> & комментарий " * 120),
    )
    rendered = admin_booking_card(huge_booking)
    assert len(rendered) <= 4096
    ElementTree.fromstring(f"<root>{rendered}</root>")


def test_admin_keyboards_paginate_beyond_page_size():
    from datetime import date
    from types import SimpleNamespace

    from ui.keyboards import admin_services_keyboard, admin_unblock_list_keyboard

    services = [
        SimpleNamespace(id=i, name=f"Услуга {i}", price=1000 + i, is_active=True)
        for i in range(1, 26)
    ]
    kb_p0 = admin_services_keyboard(services, page=0, page_size=20)
    callbacks_p0 = [btn.callback_data for row in kb_p0.inline_keyboard for btn in row]
    assert "admin_srv:1" in callbacks_p0
    assert "admin_srv:20" in callbacks_p0
    assert "admin_srv:21" not in callbacks_p0
    assert "admin:services:1" in callbacks_p0

    kb_p1 = admin_services_keyboard(services, page=1, page_size=20)
    callbacks_p1 = [btn.callback_data for row in kb_p1.inline_keyboard for btn in row]
    assert "admin_srv:21" in callbacks_p1
    assert "admin_srv:25" in callbacks_p1
    assert "admin:services:0" in callbacks_p1

    from core.models import build_block_fingerprint

    blocks = [
        SimpleNamespace(
            id=i,
            master_id=1,
            booking_date=date(2026, 12, 20),
            start_time=time(10, 0),
            end_time=time(11, 0),
            master=SimpleNamespace(full_name="Анна Иванова"),
        )
        for i in range(1, 26)
    ]
    blk_p1 = admin_unblock_list_keyboard(blocks, page=1, page_size=20)
    blk_callbacks_p1 = [btn.callback_data for row in blk_p1.inline_keyboard for btn in row]
    assert f"admin_unblock:21:{build_block_fingerprint(blocks[20])}" in blk_callbacks_p1
    assert f"admin_unblock:25:{build_block_fingerprint(blocks[24])}" in blk_callbacks_p1
    assert "admin:unblock_list:0" in blk_callbacks_p1


def test_master_assigned_card_reflects_actual_pending_vs_confirmed_status():
    from datetime import date
    from types import SimpleNamespace

    from ui.dashboards import master_assigned_card

    def _make_booking(status: str):
        return SimpleNamespace(
            id=55,
            status=status,
            booking_date=date(2026, 12, 20),
            start_time=time(11, 0),
            end_time=time(12, 0),
            price=1500,
            service=SimpleNamespace(name="Маникюр", duration_minutes=60, price=1500),
            client_name="Анна",
            client_phone="+79991112233",
            comment=None,
        )

    pending_card = master_assigned_card(_make_booking("pending"), is_auto=False)
    assert "Ожидает подтверждения администратора" in pending_card
    assert "Заказ успешно подтверждён" not in pending_card

    confirmed_card = master_assigned_card(_make_booking("confirmed"), is_auto=False)
    assert "Заказ успешно подтверждён" in confirmed_card

    auto_card = master_assigned_card(_make_booking("confirmed"), is_auto=True)
    assert "ВАМ АВТОМАТИЧЕСКИ НАЗНАЧЕН ЗАКАЗ" in auto_card


def test_format_money_preserves_kopeks_and_keeps_whole_rubles_clean():
    from decimal import Decimal
    from types import SimpleNamespace

    from ui.formatters import format_money
    from ui.keyboards import admin_services_keyboard

    assert format_money(1500) == "1 500 ₽"
    assert format_money(Decimal("2400.00")) == "2 400 ₽"
    assert format_money(Decimal("1500.50")) == "1 500,50 ₽"
    assert format_money(99.9) == "99,90 ₽"
    assert format_money(0) == "0 ₽"
    assert format_money(float("nan")) == "0 ₽"

    kb = admin_services_keyboard(
        [SimpleNamespace(id=1, name="Покрытие", price=Decimal("1500.50"), is_active=True)]
    )
    assert "1 500,50 ₽" in kb.inline_keyboard[0][0].text


def test_schedule_dashboard_expected_revenue_matches_analytics_service():
    from types import SimpleNamespace

    from core.analytics_service import calculate_schedule_stats
    from ui.dashboards import admin_schedule_dashboard

    target_date = date.today() + timedelta(days=1)

    def _row(idx: int, status: str, price: float, h: int) -> SimpleNamespace:
        return SimpleNamespace(
            id=idx,
            status=status,
            start_time=time(h, 0),
            end_time=time(h + 1, 0),
            price=price,
            client_name=f"Клиент {idx}",
            client_phone="+79991112233",
            comment=None,
            master=SimpleNamespace(full_name="Анна Смирнова"),
            service=SimpleNamespace(name="Маникюр", price=price),
        )

    bookings = [
        _row(1, "confirmed", 4900, 10),
        _row(2, "pending", 3500, 12),
        _row(3, "awaiting_client_choice", 1000, 14),
        _row(4, "cancelled_by_client", 2000, 16),
    ]
    stats = calculate_schedule_stats(bookings)
    assert stats["expected_revenue"] == 9400.0
    rendered = admin_schedule_dashboard(bookings, target_date)
    assert "Ожидаемая касса: 9 400 ₽" in rendered


def test_dashboards_budget_many_blocks_and_long_descriptions_under_4096():
    from datetime import date, time
    from types import SimpleNamespace

    from ui.dashboards import admin_schedule_dashboard, services_dashboard
    from ui.keyboards_admin import admin_services_keyboard, admin_unblock_list_keyboard

    blocks = [
        SimpleNamespace(
            id=i,
            master_id=1,
            booking_date=date(2026, 12, 30),
            start_time=time(10, 0),
            end_time=time(11, 0),
            reason="Очень длинный технический перерыв " * 4,
            master=SimpleNamespace(full_name="Анна Смирнова"),
        )
        for i in range(1, 41)
    ]
    sched_html = admin_schedule_dashboard([], date(2026, 12, 30), blocks=blocks)
    assert len(sched_html) <= 4096
    assert "<b>Заблокированные интервалы:</b>" in sched_html
    assert "Показаны первые" in sched_html

    services = [
        SimpleNamespace(id=i, category="Маникюр", name=f"Услуга {i}", duration_minutes=60, price=1500, description="Описание " * 250, is_active=True)
        for i in range(1, 15)
    ]
    srv_html = services_dashboard(services)
    assert len(srv_html) <= 4096
    assert "<b>Категория:" in srv_html

    # Default page_size is capped at 8 rows (plus nav + menu buttons)
    kb_blk = admin_unblock_list_keyboard(blocks)
    assert len([r for r in kb_blk.inline_keyboard if r[0].callback_data.startswith("admin_unblock:")]) == 8
    kb_srv = admin_services_keyboard(services)
    assert len([r for r in kb_srv.inline_keyboard if r[0].callback_data.startswith("admin_srv:")]) == 8

