from __future__ import annotations

import re
import sys
from datetime import date, datetime, time, timedelta
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.catalog_service import get_all_masters
from core.config import get_salon_now, settings
from core.database import get_session
from core.exceptions import BookingConflictError, EntityNotFoundError
from core.logger import setup_logger
from core.schedule_service import (
    block_time_interval,
    build_block_fingerprint,
    get_blocked_interval_by_id,
    get_blocked_intervals,
    unblock_time_interval,
)
from handlers.telegram_utils import parse_callback_int, safe_edit_text
from ui.formatters import escape, format_date, format_short_weekday_date
from ui.keyboards_admin import (
    admin_main_keyboard,
    admin_unblock_confirmation_keyboard,
    admin_unblock_list_keyboard,
)

logger = setup_logger("handlers.admin_blocks")
admin_blocks_router = Router(name="admin_blocks")

_DEFAULT_GET_SESSION = get_session

_BLOCK_REASON_CODES = {
    "lunch": "Обед",
    "break": "Перерыв",
    "dayoff": "Выходной",
}
_BLOCK_REASON_TO_CODE = {label: code for code, label in _BLOCK_REASON_CODES.items()}


def _open_session() -> Any:
    """Resolve get_session while honoring monkeypatches applied to handlers.admin_catalog."""
    facade = sys.modules.get("handlers.admin_catalog")
    if facade is not None:
        facade_get_session = getattr(facade, "get_session", _DEFAULT_GET_SESSION)
        if facade_get_session is not _DEFAULT_GET_SESSION:
            return facade_get_session()
    return get_session()


def check_admin(user_id: int) -> bool:
    return settings.is_admin(user_id)


def _parse_list_page(event: Message | CallbackQuery) -> int:
    if not isinstance(event, CallbackQuery) or not event.data:
        return 0
    parts = event.data.split(":")
    if len(parts) > 2:
        parsed = parse_callback_int(parts[2])
        return parsed if parsed is not None else 0
    return 0


@admin_blocks_router.callback_query(F.data == "admin:block_prompt")
async def cb_block_prompt(call: CallbackQuery, state: FSMContext) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    await state.clear()
    await call.answer()

    async with _open_session() as session:
        masters = await get_all_masters(session, include_inactive=False)

    rows = [
        [
            InlineKeyboardButton(
                text=f"{m.full_name} ({m.specialization})",
                callback_data=f"admin_blk_m:{m.id}",
                style="primary",
            )
        ]
        for m in masters
    ]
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


@admin_blocks_router.callback_query(F.data.startswith("admin_blk_m:"))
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
    rows = [
        [
            InlineKeyboardButton(
                text=format_short_weekday_date(d),
                callback_data=f"admin_blk_d:{master_id}:{d.isoformat()}",
                style="primary",
            )
            for d in dates[i : i + 3]
        ]
        for i in range(0, len(dates), 3)
    ]
    rows.append([
        InlineKeyboardButton(text="Назад к выбору мастера", callback_data="admin:block_prompt", style="primary")
    ])
    text = (
        f"<b>БЛОКИРОВКА ВРЕМЕНИ (Мастер #{master_id})</b>\n\n"
        "Выберите день для блокировки:"
    )
    await safe_edit_text(call.message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@admin_blocks_router.callback_query(F.data.startswith("admin_blk_d:"))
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


@admin_blocks_router.callback_query(F.data.startswith("admin_blk_set:"))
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

    async with _open_session() as session:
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


@admin_blocks_router.message(Command("block"))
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

        async with _open_session() as session:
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


@admin_blocks_router.message(Command("unblock"))
@admin_blocks_router.callback_query(F.data == "admin:unblock_list")
@admin_blocks_router.callback_query(F.data.regexp(r"^admin:unblock_list:\d+$"))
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

    page = _parse_list_page(event)
    async with _open_session() as session:
        text, kb = await _build_unblock_list_view(session, page=page)

    if isinstance(event, CallbackQuery):
        await safe_edit_text(event.message, text, reply_markup=kb)
    else:
        await event.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_blocks_router.callback_query(F.data.regexp(r"^admin_unblock:\d+(?::[0-9a-f]{12})?$"))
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

    async with _open_session() as session:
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


@admin_blocks_router.callback_query(F.data.regexp(r"^admin_unblock:\d+(?::[0-9a-f]{12})?:confirm$"))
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
    async with _open_session() as session:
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


@admin_blocks_router.message(F.text.regexp(r"^/unblock_(\d+)(?:@\w+)?$"))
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

    async with _open_session() as session:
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
