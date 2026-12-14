import html
from typing import Optional, Tuple

from core.models import Booking, get_booking_duration_minutes
from ui.dashboards import admin_booking_card, get_booking_price
from ui.formatters import clip_text, escape, format_date, format_money, format_time


def master_claim_summary(booking: Booking) -> str:
    """Format compact booking summary used in master claim broadcast cards."""
    srv_name = escape(clip_text(booking.service.name if booking.service else "Услуга", 80))
    dur = get_booking_duration_minutes(booking)
    return (
        f" ├ Дата: {format_date(booking.booking_date)}\n"
        f" ├ Время: {format_time(booking.start_time)} — {format_time(booking.end_time)} ({dur} мин)\n"
        f" ├ Услуга: {srv_name}\n"
        f" └ Стоимость: {format_money(get_booking_price(booking))}"
    )


def format_booking_summary_fields(booking: Booking) -> Tuple[str, str, str, str, str]:
    """Escape master, client, phone, date, and time fields for HTML messages."""
    master_name = html.escape(clip_text(booking.master.full_name, 80)) if booking.master else "Мастер"
    raw_name = (
        (booking.client_name or "").strip()
        or ((booking.client_user.full_name or "").strip() if booking.client_user else "")
        or "Клиент"
    )
    raw_phone = (
        (booking.client_phone or "").strip()
        or ((booking.client_user.phone or "").strip() if booking.client_user else "")
    )
    client_name = html.escape(clip_text(raw_name, 100))
    client_phone = html.escape(clip_text(raw_phone, 32))
    date_str = booking.booking_date.strftime("%d.%m.%Y")
    time_str = booking.start_time.strftime("%H:%M")
    return master_name, client_name, client_phone, date_str, time_str


def admin_master_claimed_message(booking: Booking) -> str:
    master_name, client_name, client_phone, date_str, time_str = format_booking_summary_fields(booking)
    phone_suffix = f" ({client_phone})" if client_phone else ""
    return (
        f"<b>Заказ #{booking.id} взят мастером!</b>\n\n"
        f"Мастер: {master_name}\n"
        f"Клиент: {client_name}{phone_suffix}\n"
        f"Дата: {date_str} {time_str}"
    )


def admin_master_declined_message(booking: Booking, master_name: str) -> str:
    _, client_name, _, _, _ = format_booking_summary_fields(booking)
    return (
        f"<b>Мастер отказался от заказа #{booking.id}!</b>\n\n"
        f"Мастер: {html.escape(master_name)}\n"
        f"Клиент: {client_name}\n"
        f"Клиенту предложено выбрать другого мастера (ожидание 10 мин)."
    )


def admin_all_declined_message(booking: Booking) -> str:
    _, client_name, _, date_str, time_str = format_booking_summary_fields(booking)
    return (
        f"<b>Все мастера отклонили заказ #{booking.id}!</b>\n\n"
        f"Клиент: {client_name}\n"
        f"Дата: {date_str} {time_str}\n"
        f"Свободных мастеров не осталось, заявка отменена. Свяжитесь с клиентом при необходимости: /booking_{booking.id}"
    )


def admin_auto_assigned_message(booking: Booking, master_name: str) -> str:
    return (
        f"<b>Внимание:</b> Заявка #{booking.id} автоматически закреплена за мастером "
        f"<b>{html.escape(master_name)}</b> (по истечении времени ожидания)."
    )


def admin_expired_cancelled_message(booking: Booking) -> str:
    return (
        f"<b>Заявка #{booking.id} отменена (истёк срок ожидания назначения)!</b>\n\n"
        f"Ни один мастер не взял заказ в установленный срок. Время освобождено для других клиентов. Карточка: /booking_{booking.id}"
    )


def booking_status_header(booking: Booking) -> str:
    status_titles = {
        "confirmed": f"<b>Заявка #{booking.id} подтверждена!</b>",
        "completed": f"<b>Визит #{booking.id} успешно завершён и оплачен!</b>",
        "cancelled_by_admin": f"<b>Заявка #{booking.id} отменена администратором</b>",
        "cancelled_by_client": f"<b>Заявка #{booking.id} отменена клиентом</b>",
        "awaiting_client_choice": f"<b>Заявка #{booking.id} ожидает решения клиента</b>",
        "pending": f"<b>НОВАЯ ЗАЯВКА НА ЗАПИСЬ #{booking.id}</b>",
    }
    return status_titles.get(booking.status, f"<b>КАРТОЧКА ЗАПИСИ #{booking.id}</b>")


def render_admin_card_text(booking: Booking) -> str:
    return f"{booking_status_header(booking)}\n\n{admin_booking_card(booking)}"


def render_master_card_text(booking: Booking, *, is_assigned: bool, is_actionable: bool) -> str:
    title = booking_status_header(booking)
    if not is_assigned and is_actionable:
        title = f"<b>Заявка #{booking.id} переназначена другому мастеру</b>"
    if not is_assigned:
        srv_name = escape(clip_text(booking.service.name if booking.service else "Услуга", 80))
        return (
            f"{title}\n\n"
            f" ├ Дата: {format_date(booking.booking_date)}\n"
            f" ├ Время: {format_time(booking.start_time)} — {format_time(booking.end_time)}\n"
            f" └ Услуга: {srv_name}"
        )
    return f"{title}\n\n{admin_booking_card(booking)}"


def render_master_claim_sync_text(
    booking: Booking,
    *,
    is_assigned_chat: bool,
    claim_summary: str,
) -> Tuple[str, Optional[str]]:
    """Return rendered HTML text and keyboard kind ('assigned', 'claim', or None) for a master claim card."""
    if booking.status == "confirmed":
        if is_assigned_chat:
            assigned_text = (
                f"<b>ВЫ ЗАКРЕПЛЕНЫ ЗА ЗАКАЗОМ #{booking.id}</b>\n\n"
                f"{admin_booking_card(booking)}"
            )
            return assigned_text, "assigned"
        m_name = html.escape(booking.master.full_name) if booking.master else "другим мастером"
        claimed_text = (
            f"<b>ЗАКАЗ #{booking.id} УЖЕ ПРИНЯТ</b>\n\n"
            f"Заказ закреплён за мастером: <b>{m_name}</b>\n\n"
            f"{claim_summary}"
        )
        return claimed_text, None
    if booking.status in ("cancelled_by_admin", "cancelled_by_client"):
        return f"<b>ЗАКАЗ #{booking.id} ОТМЕНЕН</b>\n\n{claim_summary}", None
    if booking.status == "awaiting_client_choice":
        await_text = (
            f"<b>ЗАКАЗ #{booking.id} ОЖИДАЕТ РЕШЕНИЯ КЛИЕНТА</b>\n\n"
            f"Клиенту предложен выбор другого мастера.\n\n"
            f"{claim_summary}"
        )
        return await_text, None
    if booking.status == "completed":
        return f"<b>ЗАКАЗ #{booking.id} ЗАВЕРШЕН</b>\n\n{claim_summary}", None
    return f"<b>СВОБОДНЫЙ ЗАКАЗ #{booking.id}</b>\n\n{claim_summary}", "claim"
