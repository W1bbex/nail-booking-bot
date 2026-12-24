from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

from core.config import settings
from core.models import ACTIVE_BOOKING_STATUSES, Booking, Service, get_booking_duration_minutes
from ui.formatters import clip_text, escape, format_date, format_money, format_status, format_time
from ui.icons import tg_icon


def get_booking_price(b: Booking) -> float:
    if getattr(b, "price", None) is not None:
        return float(b.price)
    if getattr(b, "service", None) and getattr(b.service, "price", None) is not None:
        return float(b.service.price)
    return 0.0


def start_dashboard(is_admin: bool = False) -> str:
    salon = settings.salon
    name_str = salon.get('name', 'Nail Atelier').upper()
    lines = [
        f"<b>{tg_icon('info')} {escape(name_str)}</b>",
        f"<i>{escape(salon.get('tagline', 'Студия эстетического маникюра'))}</i>",
        "",
        f"<b>{tg_icon('info')} Информация о студии:</b>",
        f" ├ Адрес: {escape(salon.get('address', ''))}",
        f" ├ Режим: {escape(salon.get('working_hours', ''))}",
        f" └ Телефон: {escape(salon.get('phone', ''))}",
        "",
        f"<b>{tg_icon('clock')} Онлайн-запись:</b>",
        " ├ Выберите услугу, мастера и свободное время",
        " └ Управление записями доступно через Mini App и меню",
    ]
    if is_admin:
        lines.extend([
            "",
            "<b>Режим администратора:</b>",
            " └ Вам доступны управление расписанием и подтверждение заявок",
        ])
    return "\n".join(lines)


def my_bookings_dashboard(bookings: list[Booking]) -> str:
    lines = [
        f"<b>{tg_icon('user')} МОИ ЗАПИСИ</b>",
        "",
    ]
    if not bookings:
        lines.extend([
            "<b>Активных записей не найдено</b>",
            " └ Нажмите «Записаться», чтобы выбрать услугу и время визита.",
        ])
        return "\n".join(lines)

    lines.append(f"Всего записей: {len(bookings)}")
    lines.append("")

    shown = 0
    for i, b in enumerate(bookings, 1):
        entry_lines = [
            f"<b>Запись #{b.id}</b> · {format_status(b.status)}",
            f" ├ Услуга: {escape(b.service.name if b.service else 'Услуга')}",
            f" ├ Мастер: {escape(b.master.full_name if b.master else 'Мастер')}",
            f" ├ Дата: {format_date(b.booking_date)} · {format_time(b.start_time)}—{format_time(b.end_time)}",
            f" └ Стоимость: {format_money(get_booking_price(b))}",
        ]
        candidate_len = sum(len(ln) + 1 for ln in lines) + sum(len(ln) + 1 for ln in entry_lines)
        if shown >= 12 or candidate_len > 3700:
            lines.append(f"<i>Показаны последние {shown} из {len(bookings)} записей. Полная история доступна в Mini App.</i>")
            break
        lines.extend(entry_lines)
        if i < len(bookings):
            lines.append("")
        shown += 1

    return "\n".join(lines)


def services_dashboard(services: list[Service]) -> str:
    lines = [
        f"<b>{tg_icon('clock')} ПРАЙС-ЛИСТ И КАТАЛОГ УСЛУГ</b>",
        "<i>Все материалы стерильны, одноразовые расходники для каждого клиента</i>",
        "",
    ]

    # Group by category
    categories: dict[str, list[Service]] = {}
    for s in services:
        categories.setdefault(s.category, []).append(s)

    footer = "Для быстрой записи с выбором времени откройте Mini App."
    truncated = False
    for cat_name, cat_services in categories.items():
        cat_header = f"<b>Категория: {escape(cat_name)}</b>"
        if sum(len(ln) + 1 for ln in lines) + len(cat_header) > 3700:
            truncated = True
            break
        lines.append(cat_header)
        for i, s in enumerate(cat_services):
            is_last = (i == len(cat_services) - 1)
            prefix = " └ " if is_last else " ├ "
            svc_lines = [
                f"{prefix}<b>{escape(clip_text(s.name, 80))}</b> · {s.duration_minutes} мин · {format_money(s.price)}"
            ]
            if s.description:
                subprefix = "    " if is_last else " │  "
                svc_lines.append(f"{subprefix}<i>{escape(clip_text(s.description, 160))}</i>")
            if sum(len(ln) + 1 for ln in lines) + sum(len(ln) + 1 for ln in svc_lines) > 3750:
                truncated = True
                break
            lines.extend(svc_lines)
        if truncated:
            break
        lines.append("")

    if truncated:
        lines.append("<i>Список сокращён под лимит Telegram. Полный прайс-лист открыт в Mini App.</i>")
    lines.append(footer)
    return "\n".join(lines)


def about_dashboard() -> str:
    salon = settings.salon
    name_str = salon.get('name', 'Nail Atelier').upper()
    desc = (salon.get('description') or '').strip()
    lines = [
        f"<b>{tg_icon('info')} О СТУДИИ {escape(name_str)}</b>",
        f"<i>{escape(salon.get('tagline', ''))}</i>",
        "",
    ]
    if desc:
        lines.extend([
            escape(desc),
            "",
        ])
    return "\n".join(lines)


def contact_dashboard() -> str:
    salon = settings.salon
    landmark = (salon.get('landmark') or '').strip()
    contact_tg = (salon.get('contact_telegram') or salon.get('admin_contact') or '').strip()

    loc_items = [
        f"Адрес: {escape(salon.get('address', ''))}",
        f"Режим работы: {escape(salon.get('working_hours', ''))}",
    ]
    if landmark:
        loc_items.append(f"Ориентир: {escape(landmark)}")

    comm_items = [
        f"Телефон: {escape(salon.get('phone', ''))}",
    ]
    if contact_tg:
        comm_items.append(f"Telegram / WhatsApp: {escape(contact_tg)}")
    comm_items.append("Онлайн-запись: круглосуточно через Telegram Mini App")

    lines = [
        f"<b>{tg_icon('user')} КОНТАКТЫ И АДРЕС</b>",
        "",
        "<b>Локация и график:</b>",
    ]
    for idx, item in enumerate(loc_items):
        prefix = " └ " if idx == len(loc_items) - 1 else " ├ "
        lines.append(f"{prefix}{item}")

    lines.extend([
        "",
        "<b>Связь с администратором:</b>",
    ])
    for idx, item in enumerate(comm_items):
        prefix = " └ " if idx == len(comm_items) - 1 else " ├ "
        lines.append(f"{prefix}{item}")

    return "\n".join(lines)


def _append_schedule_blocks(lines: list[str], blocks: Sequence[Any], budget: int = 1600) -> None:
    if not blocks:
        return
    lines.append("<b>Заблокированные интервалы:</b>")
    shown_blocks = 0
    for idx, blk in enumerate(blocks):
        m_name = blk.master.full_name if blk.master else "Мастер"
        connector = "└" if idx == len(blocks) - 1 else "├"
        row = (
            f" {connector} {format_time(blk.start_time)}—{format_time(blk.end_time)} · "
            f"{escape(clip_text(m_name, 80))} ({escape(clip_text(blk.reason, 120))}) · /unblock_{blk.id}"
        )
        if sum(len(ln) + 1 for ln in lines) + len(row) > budget:
            lines.append(f"<i>Показаны первые {shown_blocks} из {len(blocks)} блокировок.</i>")
            break
        lines.append(row)
        shown_blocks += 1
    lines.append("")


def admin_schedule_dashboard(bookings: list[Booking], target_date: date, blocks: list[Any] | None = None) -> str:
    active_count = sum(1 for b in bookings if b.status in ACTIVE_BOOKING_STATUSES)
    total_rev = sum(
        get_booking_price(b)
        for b in bookings
        if b.status in ("confirmed", "completed", "pending", "awaiting_client_choice")
    )
    done_rev = sum(get_booking_price(b) for b in bookings if b.status == "completed")
    done_count = sum(1 for b in bookings if b.status == "completed")

    lines = [
        f"<b>{tg_icon('clock')} РАСПИСАНИЕ СТУДИИ НА {format_date(target_date)}</b>",
        f" ├ Активных визитов: {active_count} · Ожидаемая касса: {format_money(total_rev)}",
        f" └ Завершено и оплачено: {done_count} ({format_money(done_rev)})",
        "",
    ]
    if blocks:
        _append_schedule_blocks(lines, blocks)

    if not bookings:
        lines.extend([
            "<b>Записей клиентов на эту дату нет</b>",
            " └ Свободные окна открыты для онлайн-бронирования.",
        ])
        return "\n".join(lines)

    shown = 0
    for i, b in enumerate(bookings, 1):
        entry_lines = [
            f"<b>{format_time(b.start_time)}—{format_time(b.end_time)}</b> · "
            f"Запись #{b.id} {format_status(b.status)}",
            f" ├ Клиент: {escape(clip_text(b.client_name, 80))} · {escape(clip_text(b.client_phone, 32))}",
            f" ├ Мастер: {escape(clip_text(b.master.full_name if b.master else 'Мастер', 80))}",
            f" ├ Услуга: {escape(clip_text(b.service.name if b.service else 'Услуга', 80))} ({format_money(get_booking_price(b))})",
        ]
        if b.comment:
            entry_lines.append(f" ├ Пожелания: <i>{escape(clip_text(b.comment, 200))}</i>")
        entry_lines.append(f" └ Управление: /booking_{b.id}")
        if sum(len(ln) + 1 for ln in lines) + sum(len(ln) + 1 for ln in entry_lines) > 3800:
            lines.append(f"<i>Показаны первые {shown} из {len(bookings)} записей. Полный график — в Mini App.</i>")
            break
        lines.extend(entry_lines)
        if i < len(bookings):
            lines.append("")
        shown += 1

    return "\n".join(lines)


def admin_booking_card(b: Booking) -> str:
    tg_link = (
        f"<a href='tg://user?id={b.client_user.telegram_id}'>Написать в Telegram</a>"
        if (b.client_user and b.client_user.telegram_id and b.client_user.telegram_id > 0)
        else "Не привязан"
    )
    lines = [
        f"<b>{tg_icon('user')} КАРТОЧКА ЗАПИСИ #{b.id}</b>",
        f"Статус: <b>{format_status(b.status)}</b>",
        "",
        "<b>Параметры визита:</b>",
        f" ├ Дата: {format_date(b.booking_date)}",
        f" ├ Время: {format_time(b.start_time)} — {format_time(b.end_time)} ({get_booking_duration_minutes(b)} мин)",
        f" ├ Мастер: {escape(clip_text(b.master.full_name if b.master else 'Мастер', 80))}",
        f" └ Услуга: {escape(clip_text(b.service.name if b.service else 'Услуга', 80))}",
        "",
        "<b>Данные клиента:</b>",
        f" ├ Имя: {escape(clip_text(b.client_name, 100))}",
        f" ├ Телефон: {escape(clip_text(b.client_phone, 32))}",
        f" ├ Telegram: {tg_link} (ID: <code>{b.client_user.telegram_id if b.client_user else '—'}</code>)",
        f" └ Комментарий: {escape(clip_text(b.comment, 500)) if b.comment else 'Без комментария'}",
        "",
        f"Стоимость к оплате: <b>{format_money(get_booking_price(b))}</b>",
    ]
    return "\n".join(lines)


def notification_new_booking(b: Booking) -> str:
    lines = [
        f"<b>{tg_icon('clock')} НОВАЯ ЗАЯВКА НА ЗАПИСЬ</b>",
        f"Номер заявки: <b>#{b.id}</b>",
        "",
        "<b>Детали записи:</b>",
        f" ├ Дата: {format_date(b.booking_date)} · {format_time(b.start_time)}—{format_time(b.end_time)}",
        f" ├ Мастер: {escape(clip_text(b.master.full_name if b.master else 'Мастер', 80))}",
        f" ├ Услуга: {escape(clip_text(b.service.name if b.service else 'Услуга', 80))}",
        f" └ Стоимость: {format_money(get_booking_price(b))}",
        "",
        "<b>Клиент:</b>",
        f" ├ {escape(clip_text(b.client_name, 100))} ({escape(clip_text(b.client_phone, 32))})",
        f" └ Комментарий: {escape(clip_text(b.comment, 500)) if b.comment else '—'}",
        "",
        "Требуется действие администратора:",
    ]
    return "\n".join(lines)


def notification_client_booking_created(b: Booking) -> str:
    salon = settings.salon
    lines = [
        f"<b>{tg_icon('clock')} ЗАЯВКА НА ЗАПИСЬ ОТПРАВЛЕНА</b>",
        f"Номер заявки: <b>#{b.id}</b> · <i>Ожидает подтверждения</i>",
        "",
        "<b>Детали визита:</b>",
        f" ├ Дата: {format_date(b.booking_date)}",
        f" ├ Время: {format_time(b.start_time)} — {format_time(b.end_time)}",
        f" ├ Мастер: {escape(clip_text(b.master.full_name if b.master else 'Мастер', 80))}",
        f" ├ Услуга: {escape(clip_text(b.service.name if b.service else 'Услуга', 80))}",
        f" └ Стоимость: {format_money(get_booking_price(b))}",
        "",
        f"Адрес студии: {escape(clip_text(salon.get('address', ''), 160))}",
        "",
        "Мы сообщим вам, как только визит будет подтверждён администратором. "
        "Управлять визитом можно в разделе «Мои записи».",
    ]
    return "\n".join(lines)


def notification_booking_confirmed(b: Booking) -> str:
    lines = [
        f"<b>{tg_icon('check')} ВАША ЗАПИСЬ ПОДТВЕРЖДЕНА</b>",
        f"Номер записи: <b>#{b.id}</b>",
        "",
        "<b>Детали визита:</b>",
        f" ├ Дата: {format_date(b.booking_date)}",
        f" ├ Время: {format_time(b.start_time)} — {format_time(b.end_time)}",
        f" ├ Мастер: {escape(clip_text(b.master.full_name if b.master else 'Мастер', 80))}",
        f" ├ Услуга: {escape(clip_text(b.service.name if b.service else 'Услуга', 80))}",
        f" └ Адрес: {escape(clip_text(settings.salon.get('address', ''), 160))}",
        "",
        "Ждём вас в студии! Если ваши планы изменятся, пожалуйста, предупредите нас заранее.",
    ]
    return "\n".join(lines)


def master_start_dashboard(master_name: str) -> str:
    salon = settings.salon
    lines = [
        f"<b>{tg_icon('user')} КАБИНЕТ МАСТЕРА · {escape(clip_text(master_name, 80).upper())}</b>",
        f"<i>Студия {escape(clip_text(salon.get('name', 'Nail Atelier'), 80))}</i>",
        "",
        "<b>Статус авторизации:</b>",
        " ├ Аккаунт успешно синхронизирован с Telegram",
        " ├ Вам будут поступать уведомления о новых заказах студии",
        " └ Вы можете принимать свободные заказы и просматривать график",
        "",
        "Используйте кнопки меню или Mini App для навигации.",
    ]
    return "\n".join(lines)


def master_order_broadcast_card(b: Booking) -> str:
    lines = [
        f"<b>{tg_icon('clock')} СВОБОДНЫЙ ЗАКАЗ #{b.id}</b>",
        "<i>Клиент выбрал вариант «Любой свободный мастер»</i>",
        "",
        "<b>Параметры визита:</b>",
        f" ├ Дата: {format_date(b.booking_date)}",
        f" ├ Время: {format_time(b.start_time)} — {format_time(b.end_time)} ({get_booking_duration_minutes(b)} мин)",
        f" ├ Услуга: {escape(clip_text(b.service.name if b.service else 'Услуга', 80))}",
        f" └ Стоимость: {format_money(get_booking_price(b))}",
        "",
        "Нажмите кнопку ниже, чтобы забрать заказ себе:",
    ]
    return "\n".join(lines)


def master_assigned_card(
    b: Booking,
    is_auto: bool = False,
    *,
    is_actionable: bool = True,
) -> str:
    if is_auto:
        icon = tg_icon("check")
        title = "ВАМ АВТОМАТИЧЕСКИ НАЗНАЧЕН ЗАКАЗ"
        subtitle = "Назначен по правилу наименьшей дневной нагрузки"
    elif b.status == "pending":
        icon = tg_icon("clock")
        title = "НОВАЯ ЗАЯВКА К ВАМ"
        subtitle = "Ожидает подтверждения администратора"
    else:
        icon = tg_icon("check")
        title = "ВЫ ЗАКРЕПЛЕНЫ ЗА ЗАКАЗОМ"
        subtitle = "Заказ успешно подтверждён"
    lines = [
        f"<b>{icon} {title} #{b.id}</b>",
        f"<i>{subtitle}</i>",
        "",
        "<b>Параметры визита:</b>",
        f" ├ Дата: {format_date(b.booking_date)}",
        f" ├ Время: {format_time(b.start_time)} — {format_time(b.end_time)}",
        f" ├ Услуга: {escape(clip_text(b.service.name if b.service else 'Услуга', 80))}",
        f" └ Стоимость: {format_money(get_booking_price(b))}",
        "",
        "<b>Клиент:</b>",
        f" ├ {escape(clip_text(b.client_name, 100))} ({escape(clip_text(b.client_phone, 32))})",
        f" └ Пожелания: {escape(clip_text(b.comment, 500)) if b.comment else 'Без комментария'}",
    ]
    if is_actionable:
        lines.extend([
            "",
            "Если у вас возник форс-мажор, вы можете отказаться от выполнения заказа:",
        ])
    return "\n".join(lines)


def client_master_declined_message(b: Booking, master_name: str) -> str:
    lines = [
        f"<b>{tg_icon('back')} ОБНОВЛЕНИЕ ПО ЗАЯВКЕ #{b.id}</b>",
        "",
        f"Сожалеем, мастер <b>{escape(master_name)}</b> не сможет принять заказ на "
        f"{format_date(b.booking_date)} в {format_time(b.start_time)} из-за непредвиденного изменения графика.",
        "",
        "Хотите, чтобы мы автоматически подобрали другого свободного специалиста студии на это же время?",
        "<i>У вас есть 10 минут для выбора, после чего заказ будет передан свободным мастерам студии.</i>",
    ]
    return "\n".join(lines)


def notification_booking_cancelled(b: Booking, actor_role: str) -> str:
    by_text = "клиентом" if actor_role == "client" else "администратором студии"
    lines = [
        f"<b>{tg_icon('back')} ЗАПИСЬ ОТМЕНЕНА</b>",
        f"Запись #{b.id} была отменена {by_text}.",
        "",
        "<b>Детали отменённого визита:</b>",
        f" ├ Дата: {format_date(b.booking_date)}",
        f" ├ Время: {format_time(b.start_time)} — {format_time(b.end_time)}",
        f" ├ Мастер: {escape(b.master.full_name if b.master else 'Мастер')}",
        f" └ Услуга: {escape(b.service.name if b.service else 'Услуга')}",
        "",
        "Свободные слоты возвращены в расписание.",
    ]
    return "\n".join(lines)
