from datetime import date, time
from types import SimpleNamespace

import pytest

from ui.notifications import (
    admin_all_declined_message,
    admin_auto_assigned_message,
    admin_expired_cancelled_message,
    admin_master_claimed_message,
    admin_master_declined_message,
    master_claim_summary,
    render_admin_card_text,
    render_master_card_text,
    render_master_claim_sync_text,
)


def _sample_booking(
    *,
    status: str = "pending",
    master_name: str = "Анна <script>",
    client_name: str = "Оля & Co",
    comment: str = "<b>Дизайн</b>",
):
    return SimpleNamespace(
        id=42,
        status=status,
        booking_date=date(2026, 12, 6),
        start_time=time(14, 30),
        end_time=time(15, 30),
        client_name=client_name,
        client_phone="+79990001122",
        comment=comment,
        price_snapshot=2500,
        master=SimpleNamespace(id=1, full_name=master_name, telegram_id=301),
        client_user=SimpleNamespace(full_name=client_name, phone="+79990001122", telegram_id=999),
        service=SimpleNamespace(name="Маникюр & гель", duration_minutes=60, price=2500),
    )


def test_admin_notification_templates_escape_untrusted_names():
    booking = _sample_booking()

    claimed = admin_master_claimed_message(booking)
    assert "Анна &lt;script&gt;" in claimed
    assert "Оля &amp; Co" in claimed

    declined = admin_master_declined_message(booking, "Мария <bad>")
    assert "Мария &lt;bad&gt;" in declined
    assert "Оля &amp; Co" in declined

    all_declined = admin_all_declined_message(booking)
    assert "/booking_42" in all_declined
    assert "Оля &amp; Co" in all_declined

    auto_msg = admin_auto_assigned_message(booking, "Топ <Мастер>")
    assert "Топ &lt;Мастер&gt;" in auto_msg

    expired_msg = admin_expired_cancelled_message(booking)
    assert "/booking_42" in expired_msg


@pytest.mark.parametrize(
    "status,assigned_chat,expected_title,expected_kb",
    [
        ("confirmed", True, "ВЫ ЗАКРЕПЛЕНЫ ЗА ЗАКАЗОМ #42", "assigned"),
        ("confirmed", False, "ЗАКАЗ #42 УЖЕ ПРИНЯТ", None),
        ("cancelled_by_admin", False, "ЗАКАЗ #42 ОТМЕНЕН", None),
        ("cancelled_by_client", False, "ЗАКАЗ #42 ОТМЕНЕН", None),
        ("awaiting_client_choice", False, "ЗАКАЗ #42 ОЖИДАЕТ РЕШЕНИЯ КЛИЕНТА", None),
        ("completed", False, "ЗАКАЗ #42 ЗАВЕРШЕН", None),
        ("pending", False, "СВОБОДНЫЙ ЗАКАЗ #42", "claim"),
    ],
)
def test_render_master_claim_sync_text_all_statuses(status, assigned_chat, expected_title, expected_kb):
    booking = _sample_booking(status=status)
    summary = master_claim_summary(booking)
    assert "Маникюр &amp; гель" in summary
    assert "Оля" not in summary
    assert "Дизайн" not in summary

    rendered, kb_kind = render_master_claim_sync_text(
        booking,
        is_assigned_chat=assigned_chat,
        claim_summary=summary,
    )
    assert expected_title in rendered
    assert kb_kind == expected_kb


def test_render_card_helpers_for_admin_and_reassigned_master():
    booking = _sample_booking(status="confirmed")
    admin_text = render_admin_card_text(booking)
    assert "Заявка #42 подтверждена!" in admin_text
    assert "&lt;b&gt;Дизайн&lt;/b&gt;" in admin_text

    assigned = render_master_card_text(booking, is_assigned=True, is_actionable=True)
    assert "&lt;b&gt;Дизайн&lt;/b&gt;" in assigned
    assert "+79990001122" in assigned

    reassigned = render_master_card_text(booking, is_assigned=False, is_actionable=True)
    assert "переназначена другому мастеру" in reassigned
    assert "+79990001122" not in reassigned
    assert "Оля" not in reassigned
    assert "Дизайн" not in reassigned
