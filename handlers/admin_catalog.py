import math
import re
from datetime import date, datetime, time, timedelta

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.catalog_service import (
    get_all_masters,
    get_all_services,
    get_service_by_id,
    toggle_service_active,
    update_service_price,
)
from core.config import get_salon_now, settings
from core.database import get_session
from core.exceptions import BookingConflictError, EntityNotFoundError
from core.logger import setup_logger
from core.models import Service
from core.schedule_service import (
    block_time_interval,
    build_block_fingerprint,
    get_blocked_interval_by_id,
    get_blocked_intervals,
    unblock_time_interval,
)
from handlers.telegram_utils import parse_callback_int, safe_edit_text
from ui.formatters import escape, format_date, format_money, format_short_weekday_date
from ui.keyboards import (
    admin_main_keyboard,
    admin_service_item_keyboard,
    admin_services_keyboard,
    admin_unblock_confirmation_keyboard,
    admin_unblock_list_keyboard,
)

logger = setup_logger("handlers.admin_catalog")
admin_catalog_router = Router(name="admin_catalog")


class CatalogAdminStates(StatesGroup):
    waiting_service_price = State()


def check_admin(user_id: int) -> bool:
    return settings.is_admin(user_id)


_BLOCK_REASON_CODES = {
    "lunch": "Обед",
    "break": "Перерыв",
    "dayoff": "Выходной",
}
_BLOCK_REASON_TO_CODE = {label: code for code, label in _BLOCK_REASON_CODES.items()}


def _parse_list_page(event: Message | CallbackQuery) -> int:
    if not isinstance(event, CallbackQuery) or not event.data:
        return 0
    parts = event.data.split(":")
    if len(parts) > 2:
        parsed = parse_callback_int(parts[2])
        return parsed if parsed is not None else 0
    return 0


# ---------------------------------------------------------
# Block Time Intervals (Interactive & Command)
# ---------------------------------------------------------

@admin_catalog_router.callback_query(F.data == "admin:block_prompt")
async def cb_block_prompt(call: CallbackQuery, state: FSMContext) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    await state.clear()
    await call.answer()

    async with get_session() as session:
        masters = await get_all_masters(session, include_inactive=False)

    rows = []
    for m in masters:
        rows.append([
            InlineKeyboardButton(
                text=f"{m.full_name} ({m.specialization})",
                callback_data=f"admin_blk_m:{m.id}",
                style="primary",
            )
        ])
    rows.append([
        InlineKeyboardButton(
            text="Панель администратора",
            callback_data="admin:menu",
            style="primary",
        )
    ])

    text = (
        "<b>БЛОКИРОВКА ИНТЕРВАЛА ВРЕМЕНИ</b>\n\n"
        "Выберите мастера для установки перерыва или блокировки записи:\n\n"
        "<i>Или отправьте быструю команду:</i>\n"
        "<code>/block &lt;id_мастера&gt; &lt;ГГГГ-ММ-ДД&gt; &lt;ЧЧ:ММ&gt; &lt;ЧЧ:ММ&gt; [причина]</code>"
    )
    await safe_edit_text(call.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@admin_catalog_router.callback_query(F.data.startswith("admin_blk_m:"))
async def cb_block_choose_master(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    master_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if master_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    await call.answer()
    today = get_salon_now().date()
    dates = [today + timedelta(days=offset) for offset in range(14)]
    rows = [[InlineKeyboardButton(text=format_short_weekday_date(d), callback_data=f"admin_blk_d:{master_id}:{d.isoformat()}", style="primary") for d in dates[i:i + 3]] for i in range(0, len(dates), 3)]
    rows.append([InlineKeyboardButton(text="Назад к выбору мастера", callback_data="admin:block_prompt", style="primary")])
    text = (
        f"<b>БЛОКИРОВКА ВРЕМЕНИ (Мастер #{master_id})</b>\n\n"
        "Выберите день для блокировки:"
    )
    await safe_edit_text(call.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@admin_catalog_router.callback_query(F.data.startswith("admin_blk_d:"))
async def cb_block_choose_date(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    master_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if master_id is None or len(parts) < 3:
        await call.answer("Некорректные данные", show_alert=True)
        return
    try:
        target_date = date.fromisoformat(parts[2])
    except ValueError:
        await call.answer("Некорректная дата", show_alert=True)
        return
    await call.answer()
    target_date_str = target_date.isoformat()

    start_hour = int(settings.booking.get("work_start_hour", 10))
    end_hour = int(settings.booking.get("work_end_hour", 21))
    full_day_start = f"{start_hour:02d}:00"
    full_day_end = f"{end_hour:02d}:00"
    presets = [
        ("Обед (13:00 — 14:00)", "13:00", "14:00", "Обед"),
        ("Обед (14:00 — 15:00)", "14:00", "15:00", "Обед"),
        ("Утро (10:00 — 14:00)", "10:00", "14:00", "Перерыв"),
        ("Вечер (16:00 — 21:00)", "16:00", "21:00", "Перерыв"),
        (f"Весь день ({full_day_start} — {full_day_end})", full_day_start, full_day_end, "Выходной"),
    ]

    rows = []
    for label, st, et, reason in presets:
        reason_code = _BLOCK_REASON_TO_CODE.get(reason, reason)
        rows.append([
            InlineKeyboardButton(
                text=label,
                callback_data=f"admin_blk_set:{master_id}:{target_date_str}:{st.replace(':', '')}:{et.replace(':', '')}:{reason_code}",
                style="primary",
            )
        ])
    rows.append([
        InlineKeyboardButton(text="Назад", callback_data=f"admin_blk_m:{master_id}", style="primary")
    ])

    text = (
        f"<b>БЛОКИРОВКА ВРЕМЕНИ (Мастер #{master_id}, {escape(format_date(target_date))})</b>\n\n"
        "Выберите готовый интервал для закрытия записи:"
    )
    await safe_edit_text(call.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@admin_catalog_router.callback_query(F.data.startswith("admin_blk_set:"))
async def cb_block_apply(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return

    parts = call.data.split(":")
    master_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if master_id is None or len(parts) < 5 or len(parts[3]) != 4 or len(parts[4]) != 4:
        await call.answer("Некорректные данные интервала", show_alert=True)
        return
    try:
        block_date = date.fromisoformat(parts[2])
        start_time = time(int(parts[3][:2]), int(parts[3][2:]))
        end_time = time(int(parts[4][:2]), int(parts[4][2:]))
    except ValueError:
        await call.answer("Некорректные дата или время", show_alert=True)
        return
    raw_reason = parts[5] if len(parts) > 5 else "break"
    reason = _BLOCK_REASON_CODES.get(raw_reason, raw_reason)

    async with get_session() as session:
        try:
            await block_time_interval(
                session=session,
                master_id=master_id,
                block_date=block_date,
                start_time=start_time,
                end_time=end_time,
                reason=reason,
                admin_telegram_id=call.from_user.id,
            )
            await call.answer("Интервал заблокирован!")
            text = (
                f"<b>Интервал успешно заблокирован</b>\n"
                f" ├ Мастер ID: {master_id}\n"
                f" ├ Дата: {format_date(block_date)}\n"
                f" ├ Время: {start_time:%H:%M} — {end_time:%H:%M}\n"
                f" └ Причина: {escape(reason)}\n\n"
                "Слоты исключены из онлайн-записи."
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Снять блокировку", callback_data="admin:unblock_list", style="danger")],
                [InlineKeyboardButton(text="Панель администратора", callback_data="admin:menu", style="primary")],
            ])
            await safe_edit_text(call.message, text, reply_markup=kb)
        except (ValueError, LookupError) as e:
            await call.answer(str(e)[:180], show_alert=True)
        except Exception as e:
            logger.error(f"Error in cb_block_apply: {e}", exc_info=True)
            await call.answer("Не удалось заблокировать интервал. Попробуйте позже.", show_alert=True)


@admin_catalog_router.message(Command("block"))
async def handle_cmd_block(message: Message, state: FSMContext | None = None) -> None:
    if not message.from_user or not check_admin(message.from_user.id):
        await message.answer("Доступ ограничен.")
        return
    if not message.text:
        return
    if state is not None:
        await state.clear()

    parts = message.text.split(maxsplit=5)
    if len(parts) < 5:
        await message.answer(
            "<b>Формат команды блокировки:</b>\n"
            "<code>/block &lt;id_мастера&gt; &lt;ГГГГ-ММ-ДД&gt; &lt;ЧЧ:ММ&gt; &lt;ЧЧ:ММ&gt; [причина]</code>\n\n"
            "Пример: <code>/block 1 2026-11-01 13:00 14:00 Обед</code>",
            parse_mode="HTML",
        )
        return

    try:
        master_id = int(parts[1])
        block_date = datetime.strptime(parts[2], "%Y-%m-%d").date()
        st_parts = [int(x) for x in parts[3].split(":")]
        et_parts = [int(x) for x in parts[4].split(":")]
        start_time = time(st_parts[0], st_parts[1])
        end_time = time(et_parts[0], et_parts[1])
        reason = parts[5] if len(parts) > 5 else "Технический перерыв"

        async with get_session() as session:
            await block_time_interval(
                session=session,
                master_id=master_id,
                block_date=block_date,
                start_time=start_time,
                end_time=end_time,
                reason=reason,
                admin_telegram_id=message.from_user.id,
            )

        await message.answer(
            f"<b>Интервал успешно заблокирован</b>\n"
            f" ├ Мастер ID: {master_id}\n"
            f" ├ Дата: {block_date}\n"
            f" ├ Время: {start_time:%H:%M} — {end_time:%H:%M}\n"
            f" └ Причина: {escape(reason)}",
            reply_markup=admin_main_keyboard(),
            parse_mode="HTML",
        )
    except (ValueError, LookupError) as e:
        await message.answer(f"Ошибка блокировки: {escape(str(e))}", parse_mode="HTML")
    except Exception as e:
        logger.error(f"Error in handle_cmd_block: {e}", exc_info=True)
        await message.answer("Не удалось заблокировать интервал. Проверьте параметры и повторите попытку.")


# ---------------------------------------------------------
# Unblock Intervals (Interactive & Command)
# ---------------------------------------------------------

@admin_catalog_router.message(Command("unblock"))
@admin_catalog_router.callback_query(F.data == "admin:unblock_list")
@admin_catalog_router.callback_query(F.data.regexp(r"^admin:unblock_list:\d+$"))
async def handle_unblock_list(event: Message | CallbackQuery, state: FSMContext | None = None) -> None:
    if not event.from_user:
        return
    user_id = event.from_user.id
    if not check_admin(user_id):
        if isinstance(event, CallbackQuery):
            await event.answer("Доступ ограничен", show_alert=True)
        else:
            await event.answer("Доступ ограничен.")
        return
    if state is not None:
        await state.clear()

    if isinstance(event, CallbackQuery):
        await event.answer()

    today = get_salon_now().date()
    async with get_session() as session:
        active_blocks = await get_blocked_intervals(session, min_date=today)

    if not active_blocks:
        text = (
            "<b>БЛОКИРОВКИ РАСПИСАНИЯ</b>\n\n"
            "Активных заблокированных интервалов не найдено.\n"
            "Все окна доступны для онлайн-записи."
        )
        kb = admin_main_keyboard()
    else:
        page = _parse_list_page(event)
        text = (
            "<b>АКТИВНЫЕ БЛОКИРОВКИ ВРЕМЕНИ</b>\n\n"
            "Нажмите на интервал, чтобы разблокировать его:"
        )
        kb = admin_unblock_list_keyboard(active_blocks, page=page)

    if isinstance(event, CallbackQuery):
        await safe_edit_text(event.message, text, reply_markup=kb)
    else:
        await event.answer(text, reply_markup=kb, parse_mode="HTML")


async def _build_unblock_list_view(session: object, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    today = get_salon_now().date()
    active_blocks = await get_blocked_intervals(session, min_date=today)  # type: ignore[arg-type]
    if not active_blocks:
        return (
            "<b>БЛОКИРОВКИ РАСПИСАНИЯ</b>\n\n"
            "Активных заблокированных интервалов не найдено.\n"
            "Все окна доступны для онлайн-записи.",
            admin_main_keyboard(),
        )
    return (
        "<b>АКТИВНЫЕ БЛОКИРОВКИ ВРЕМЕНИ</b>\n\n"
        "Нажмите на интервал, чтобы разблокировать его:",
        admin_unblock_list_keyboard(active_blocks, page=page),
    )


def _render_service_card(s: Service) -> tuple[str, InlineKeyboardMarkup]:
    is_active = bool(s.is_active)
    status_text = "Активна (доступна для записи)" if is_active else "Скрыта из каталога"
    text = (
        f"<b>УПРАВЛЕНИЕ УСЛУГОЙ #{s.id}</b>\n\n"
        f" ├ <b>Название:</b> {escape(s.name)}\n"
        f" ├ <b>Категория:</b> {escape(s.category)}\n"
        f" ├ <b>Длительность:</b> {s.duration_minutes} мин\n"
        f" ├ <b>Текущая цена:</b> {format_money(s.price)}\n"
        f" └ <b>Статус:</b> {status_text}\n\n"
        "Выберите действие:"
    )
    return text, admin_service_item_keyboard(s.id, is_active)


@admin_catalog_router.callback_query(F.data.regexp(r"^admin_unblock:\d+(?::[0-9a-f]{12})?$"))
async def cb_admin_unblock_prompt(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    block_id = parse_callback_int(parts[1])
    token = parts[2] if len(parts) > 2 else None
    if block_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return

    async with get_session() as session:
        interval = await get_blocked_interval_by_id(session, block_id)
        if interval is None or token is None or build_block_fingerprint(interval) != token:
            text, kb = await _build_unblock_list_view(session)
            await call.answer("Список блокировок устарел — обновляем", show_alert=True)
            await safe_edit_text(call.message, text, reply_markup=kb)
            return
        m_name = interval.master.full_name if interval.master else "Мастер"
        prompt_text = (
            f"<b>Снять блокировку #{block_id}?</b>\n\n"
            f" ├ Мастер: {escape(m_name)}\n"
            f" ├ Дата: {format_date(interval.booking_date)}\n"
            f" └ Время: {interval.start_time:%H:%M} — {interval.end_time:%H:%M}\n\n"
            "Окна снова станут доступны для онлайн-записи."
        )
        await safe_edit_text(
            call.message,
            prompt_text,
            reply_markup=admin_unblock_confirmation_keyboard(block_id, token),
        )
        await call.answer()


@admin_catalog_router.callback_query(F.data.regexp(r"^admin_unblock:\d+(?::[0-9a-f]{12})?:confirm$"))
async def cb_admin_unblock_item(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return

    parts = call.data.split(":")
    block_id = parse_callback_int(parts[1])
    token = parts[2] if len(parts) == 4 else None
    if block_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    async with get_session() as session:
        if token is None:
            text, kb = await _build_unblock_list_view(session)
            await call.answer(
                "Кнопка подтверждения устарела. Выберите интервал из обновлённого списка.",
                show_alert=True,
            )
            await safe_edit_text(call.message, text, reply_markup=kb)
            return
        try:
            await unblock_time_interval(
                session,
                block_id,
                call.from_user.id,
                expected_token=token,
            )
            await call.answer("Интервал разблокирован!")
            text, kb = await _build_unblock_list_view(session)
            await safe_edit_text(call.message, text, reply_markup=kb)
        except (EntityNotFoundError, BookingConflictError) as e:
            text, kb = await _build_unblock_list_view(session)
            await call.answer(f"{str(e)[:140]} Список обновлён.", show_alert=True)
            await safe_edit_text(call.message, text, reply_markup=kb)
        except (ValueError, LookupError) as e:
            await call.answer(str(e)[:180], show_alert=True)
        except Exception as e:
            logger.error(f"Error in cb_admin_unblock_item: {e}", exc_info=True)
            await call.answer("Не удалось снять блокировку. Попробуйте позже.", show_alert=True)


@admin_catalog_router.message(F.text.regexp(r"^/unblock_(\d+)(?:@\w+)?$"))
async def handle_unblock_id_cmd(message: Message, state: FSMContext | None = None) -> None:
    if not message.from_user or not check_admin(message.from_user.id):
        await message.answer("Доступ ограничен.")
        return
    if not message.text:
        return
    if state is not None:
        await state.clear()

    m = re.match(r"^/unblock_(\d+)(?:@\w+)?$", message.text.strip())
    if not m:
        return
    block_id = int(m.group(1))

    async with get_session() as session:
        try:
            interval = await get_blocked_interval_by_id(session, block_id)
            if interval is None:
                await message.answer(
                    f"Заблокированный интервал #{block_id} не найден.",
                    reply_markup=admin_main_keyboard(),
                    parse_mode="HTML",
                )
                return
            token = build_block_fingerprint(interval)
            m_name = interval.master.full_name if interval.master else "Мастер"
            reason_text = interval.reason or "перерыв"
            prompt_text = (
                f"<b>Снять блокировку #{block_id}?</b>\n\n"
                f" ├ Мастер: {escape(m_name)}\n"
                f" ├ Дата: {format_date(interval.booking_date)}\n"
                f" ├ Время: {interval.start_time:%H:%M} — {interval.end_time:%H:%M}\n"
                f" └ Причина: {escape(reason_text)}\n\n"
                "Подтвердите удаление актуального интервала:"
            )
            await message.answer(
                prompt_text,
                reply_markup=admin_unblock_confirmation_keyboard(block_id, token),
                parse_mode="HTML",
            )
        except Exception as e:
            logger.error(f"Error in handle_unblock_id_cmd: {e}", exc_info=True)
            await message.answer("Не удалось загрузить данные блокировки. Попробуйте позже.")


# ---------------------------------------------------------
# Services & Prices Management
# ---------------------------------------------------------

@admin_catalog_router.message(Command("services_admin"))
@admin_catalog_router.callback_query(F.data == "admin:services")
@admin_catalog_router.callback_query(F.data.regexp(r"^admin:services:\d+$"))
async def handle_services_admin(event: Message | CallbackQuery, state: FSMContext) -> None:
    if not event.from_user:
        return
    user_id = event.from_user.id
    if not check_admin(user_id):
        if isinstance(event, CallbackQuery):
            await event.answer("Доступ ограничен", show_alert=True)
        else:
            await event.answer("Доступ ограничен.")
        return

    await state.clear()
    if isinstance(event, CallbackQuery):
        await event.answer()

    async with get_session() as session:
        services = await get_all_services(session, include_inactive=True, order_by_price=True)

    text = (
        "<b>УПРАВЛЕНИЕ УСЛУГАМИ И ЦЕНАМИ</b>\n\n"
        "Выберите услугу для настройки цены или видимости в онлайн-записи:\n"
        " ├ [✓] — услуга активна и доступна клиентам\n"
        " └ [✗] — услуга скрыта из каталога"
    )
    kb = admin_services_keyboard(services, page=_parse_list_page(event))

    if isinstance(event, CallbackQuery):
        await safe_edit_text(event.message, text, reply_markup=kb)
    else:
        await event.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_catalog_router.callback_query(F.data.startswith("admin_srv:"))
async def cb_service_card(call: CallbackQuery, state: FSMContext) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    service_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if service_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    await state.clear()

    async with get_session() as session:
        s = await get_service_by_id(session, service_id)

    if not s:
        await call.answer("Услуга не найдена", show_alert=True)
        return

    await call.answer()
    text, kb = _render_service_card(s)
    await safe_edit_text(call.message, text, reply_markup=kb)


@admin_catalog_router.callback_query(F.data.startswith("admin_srv_toggle:"))
async def cb_service_toggle(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return

    parts = call.data.split(":")
    service_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if service_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    if len(parts) < 3:
        async with get_session() as session:
            s = await get_service_by_id(session, service_id)
        if not s:
            await call.answer("Услуга не найдена", show_alert=True)
            return
        text, kb = _render_service_card(s)
        await call.answer("Кнопка устарела — карточка обновлена, нажмите действие ещё раз", show_alert=True)
        await safe_edit_text(call.message, text, reply_markup=kb)
        return
    if parts[2] not in ("0", "1"):
        await call.answer("Некорректные данные", show_alert=True)
        return
    target_active = parts[2] == "1"
    async with get_session() as session:
        try:
            s = await toggle_service_active(
                session,
                service_id,
                call.from_user.id,
                target_active=target_active,
            )
            state_msg = "активирована" if s.is_active else "скрыта"
            await call.answer(f"Услуга {state_msg}")
            text, kb = _render_service_card(s)
            await safe_edit_text(call.message, text, reply_markup=kb)
        except (ValueError, LookupError) as e:
            await call.answer(str(e)[:180], show_alert=True)
        except Exception as e:
            logger.error(f"Error in cb_service_toggle: {e}", exc_info=True)
            await call.answer("Не удалось изменить статус услуги. Попробуйте позже.", show_alert=True)


@admin_catalog_router.callback_query(F.data.startswith("admin_srv_price:"))
async def cb_service_price_prompt(call: CallbackQuery, state: FSMContext) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return

    parts = call.data.split(":")
    service_id = parse_callback_int(parts[1]) if len(parts) > 1 else None
    if service_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return
    async with get_session() as session:
        s = await get_service_by_id(session, service_id)

    if not s:
        await call.answer("Услуга не найдена", show_alert=True)
        return

    text = (
        f"<b>ИЗМЕНЕНИЕ ЦЕНЫ УСЛУГИ</b>\n\n"
        f"Услуга: <b>{escape(s.name)}</b>\n"
        f"Текущая цена: {format_money(s.price)}\n\n"
        "Отправьте новую цену числом в чат (например: <code>2800</code>):"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отмена", callback_data=f"admin_srv:{s.id}", style="primary")]
    ])
    edited = await safe_edit_text(call.message, text, reply_markup=kb)
    if not edited:
        await call.answer("Не удалось открыть форму изменения цены. Попробуйте снова.", show_alert=True)
        return

    await call.answer()
    prompt_msg_id = getattr(call.message, "message_id", None)
    await state.set_state(CatalogAdminStates.waiting_service_price)
    await state.update_data(
        service_id=s.id,
        prompt_message_id=prompt_msg_id if isinstance(prompt_msg_id, int) else None,
    )


@admin_catalog_router.message(
    StateFilter(CatalogAdminStates.waiting_service_price),
    F.text,
    ~F.text.startswith("/"),
)
async def handle_input_service_price(message: Message, state: FSMContext) -> None:
    if not message.from_user or not check_admin(message.from_user.id):
        await state.clear()
        return
    if not message.text:
        return

    data = await state.get_data()
    prompt_msg_id = data.get("prompt_message_id")
    reply_msg = getattr(message, "reply_to_message", None)
    reply_msg_id = getattr(reply_msg, "message_id", None)
    if (
        isinstance(prompt_msg_id, int)
        and isinstance(reply_msg_id, int)
        and reply_msg_id != prompt_msg_id
    ):
        await message.answer(
            "Вы ответили на другой запрос. Отправьте цену в ответ на актуальное сообщение или выберите услугу заново."
        )
        return
    service_id = data.get("service_id")

    val = message.text.strip().replace(" ", "").replace(",", ".")
    try:
        new_price = float(val)
        if math.isnan(new_price) or math.isinf(new_price) or new_price <= 0:
            raise ValueError()
    except ValueError:
        cancel_cb = f"admin_srv:{service_id}" if service_id else "admin:services"
        cancel_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Отмена", callback_data=cancel_cb, style="primary")]
        ])
        await message.answer(
            "Пожалуйста, введите положительное число (например: <code>2500</code>):",
            reply_markup=cancel_kb,
            parse_mode="HTML",
        )
        return

    if not service_id:
        await state.clear()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="К списку услуг", callback_data="admin:services", style="primary")]
        ])
        await message.answer("Сессия ввода цены истекла. Пожалуйста, выберите услугу заново.", reply_markup=kb)
        return

    async with get_session() as session:
        try:
            s = await update_service_price(session, service_id, new_price, message.from_user.id)
            await state.clear()
            text = (
                f"<b>Цена успешно обновлена!</b>\n\n"
                f" ├ Услуга: {escape(s.name)}\n"
                f" └ Новая цена: {format_money(s.price)}"
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Карточка услуги", callback_data=f"admin_srv:{s.id}", style="primary")],
                [InlineKeyboardButton(text="К списку услуг", callback_data="admin:services", style="primary")],
            ])
            await message.answer(text, reply_markup=kb, parse_mode="HTML")
        except (ValueError, LookupError) as e:
            await state.clear()
            err_kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="К списку услуг", callback_data="admin:services", style="primary")],
            ])
            await message.answer(
                f"Ошибка обновления цены: {escape(str(e))}",
                reply_markup=err_kb,
                parse_mode="HTML",
            )
        except Exception as e:
            logger.error(f"Error in handle_input_service_price: {e}", exc_info=True)
            retry_kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Отмена", callback_data=f"admin_srv:{service_id}", style="primary")],
            ])
            await message.answer(
                "Не удалось обновить цену услуги. Попробуйте ещё раз или нажмите Отмена.",
                reply_markup=retry_kb,
            )
