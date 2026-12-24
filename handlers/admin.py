from __future__ import annotations

import asyncio
from datetime import date, timedelta
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from core.booking_queries import list_bookings_for_date
from core.config import get_salon_now
from core.database import get_session
from core.exceptions import DomainError
from core.logger import setup_logger
from core.master_binding_service import approve_master_bind_request
from core.schedule_service import get_blocked_intervals
from handlers.admin_blocks import admin_blocks_router
from handlers.admin_bookings import admin_bookings_router
from handlers.admin_bookings import cb_admin_assign as cb_admin_assign
from handlers.admin_bookings import cb_admin_cancel as cb_admin_cancel
from handlers.admin_bookings import cb_admin_cancel_prompt as cb_admin_cancel_prompt
from handlers.admin_bookings import cb_admin_card as cb_admin_card
from handlers.admin_bookings import cb_admin_complete as cb_admin_complete
from handlers.admin_bookings import cb_admin_confirm as cb_admin_confirm
from handlers.admin_bookings import cb_admin_reassign_select as cb_admin_reassign_select
from handlers.admin_bookings import handle_booking_id_cmd as handle_booking_id_cmd
from handlers.admin_manual_booking import admin_manual_booking_router
from handlers.admin_services import admin_services_router
from handlers.master import master_router
from handlers.telegram_utils import (
    check_admin,
    is_private_chat_event,
    parse_callback_int,
    safe_edit_text,
)
from notifiers.telegram_transport import send_telegram_message
from ui.dashboards import admin_schedule_dashboard
from ui.formatters import escape
from ui.icons import tg_icon
from ui.keyboards import admin_main_keyboard, admin_schedule_nav_keyboard

logger = setup_logger("handlers.admin")
admin_router = Router(name="admin")
admin_router.message.filter(F.chat.type == "private")
admin_router.callback_query.filter(F.message.chat.type == "private")

# Include sub-routers for booking actions, master callbacks, schedule blocks, services, and manual booking FSM
admin_router.include_router(admin_bookings_router)
admin_router.include_router(master_router)
admin_router.include_router(admin_blocks_router)
admin_router.include_router(admin_services_router)
admin_router.include_router(admin_manual_booking_router)


# ---------------------------------------------------------
# Main Admin Menu
# ---------------------------------------------------------


@admin_router.message(Command("admin"))
async def handle_cmd_admin(message: Message, state: FSMContext) -> None:
    if not is_private_chat_event(message):
        return
    if not message.from_user or not check_admin(message.from_user.id):
        await message.answer("Доступ ограничен. Раздел только для администраторов.")
        return
    await state.clear()
    text = (
        "<b>ПАНЕЛЬ УПРАВЛЕНИЯ СТУДИЕЙ</b>\n\n"
        "Выберите действие для просмотра расписания или управления интервалами:"
    )
    kb = admin_main_keyboard()
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_router.callback_query(F.data == "admin:menu")
async def cb_admin_menu(call: CallbackQuery, state: FSMContext) -> None:
    if not is_private_chat_event(call):
        await call.answer("Доступно только в личном чате", show_alert=True)
        return
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    await state.clear()
    await call.answer()
    text = (
        "<b>ПАНЕЛЬ УПРАВЛЕНИЯ СТУДИЕЙ</b>\n\n"
        "Выберите действие:"
    )
    kb = admin_main_keyboard()
    await safe_edit_text(call.message, text, reply_markup=kb)


# ---------------------------------------------------------
# Schedule Navigation (Today, Tomorrow, Specific Date)
# ---------------------------------------------------------


async def _render_schedule_view(target_date: date) -> tuple[str, InlineKeyboardMarkup]:
    async with get_session() as session:
        bookings = await list_bookings_for_date(session, target_date)
        blocks = await get_blocked_intervals(session, target_date=target_date)

    text = admin_schedule_dashboard(bookings, target_date, blocks=blocks)
    kb = admin_schedule_nav_keyboard(target_date)
    return text, kb


@admin_router.message(Command("schedule"))
async def handle_cmd_schedule(message: Message, state: FSMContext | None = None) -> None:
    if not is_private_chat_event(message):
        return
    if not message.from_user or not check_admin(message.from_user.id):
        await message.answer("Доступ ограничен.")
        return
    if state is not None:
        await state.clear()

    today = get_salon_now().date()
    text, kb = await _render_schedule_view(today)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_router.callback_query(F.data == "admin:schedule_today")
async def cb_schedule_today(call: CallbackQuery, state: FSMContext) -> None:
    if not is_private_chat_event(call):
        await call.answer("Доступно только в личном чате", show_alert=True)
        return
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    await state.clear()
    await call.answer()
    today = get_salon_now().date()
    text, kb = await _render_schedule_view(today)
    await safe_edit_text(call.message, text, reply_markup=kb)


@admin_router.callback_query(F.data == "admin:schedule_tomorrow")
async def cb_schedule_tomorrow(call: CallbackQuery, state: FSMContext) -> None:
    if not is_private_chat_event(call):
        await call.answer("Доступно только в личном чате", show_alert=True)
        return
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    await state.clear()
    await call.answer()
    tomorrow = get_salon_now().date() + timedelta(days=1)
    text, kb = await _render_schedule_view(tomorrow)
    await safe_edit_text(call.message, text, reply_markup=kb)


@admin_router.callback_query(F.data.startswith("admin:schedule_date:"))
async def cb_schedule_date(call: CallbackQuery, state: FSMContext) -> None:
    if not is_private_chat_event(call):
        await call.answer("Доступно только в личном чате", show_alert=True)
        return
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    await state.clear()
    await call.answer()
    parts = call.data.split(":")
    try:
        target_date = date.fromisoformat(parts[2])
    except (ValueError, IndexError):
        target_date = get_salon_now().date()

    text, kb = await _render_schedule_view(target_date)
    await safe_edit_text(call.message, text, reply_markup=kb)


@admin_router.callback_query(F.data.regexp(r"^admin_mbind:\d+:\d+:(approve|decline)$"))
async def cb_admin_master_bind_decision(call: CallbackQuery) -> None:
    if not call.from_user or not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    if not call.data:
        return
    parts = call.data.split(":")
    master_id = parse_callback_int(parts[1])
    candidate_tg_id = parse_callback_int(parts[2])
    action = parts[3]
    if master_id is None or candidate_tg_id is None:
        await call.answer("Некорректные данные", show_alert=True)
        return

    if action == "decline":
        async with get_session() as session:
            from core.catalog_service import get_master_by_id

            cur_master = await get_master_by_id(session, master_id)
            if cur_master is not None and cur_master.telegram_id is not None:
                await safe_edit_text(
                    call.message,
                    (
                        "<b>Карточка устарела</b>\n\n"
                        f"Мастер <b>{escape(cur_master.full_name)}</b> (#{master_id}) уже привязан "
                        f"к Telegram ID <code>{cur_master.telegram_id}</code>."
                    ),
                    reply_markup=None,
                )
                await call.answer("Мастер уже привязан", show_alert=True)
                return
        await safe_edit_text(
            call.message,
            (
                "<b>Запрос на привязку отклонён</b>\n\n"
                f"Мастер #{master_id} не привязан к Telegram ID <code>{candidate_tg_id}</code>."
            ),
            reply_markup=None,
        )
        await call.answer("Отклонено")
        return

    async with get_session() as session:
        try:
            master = await approve_master_bind_request(
                session,
                master_id,
                candidate_tg_id,
                call.from_user.id,
            )
            await safe_edit_text(
                call.message,
                (
                    "<b>Привязка мастера подтверждена</b>\n\n"
                    f" ├ Мастер: <b>{escape(master.full_name)}</b> (#{master.id})\n"
                    f" └ Telegram ID: <code>{master.telegram_id}</code>"
                ),
                reply_markup=None,
            )
            if call.bot:
                try:
                    await send_telegram_message(
                        call.bot,
                        candidate_tg_id,
                        f"<b>Доступ мастера подтверждён</b>\n\nВаш Telegram привязан к профилю «{escape(master.full_name)}».",
                    )
                except Exception as notify_err:
                    logger.warning(f"Could not notify master {candidate_tg_id} after bind approval: {notify_err}")
            await call.answer("Мастер привязан!")
        except (DomainError, ValueError, LookupError, PermissionError) as e:
            await call.answer(str(e)[:180], show_alert=True)
        except Exception as e:
            logger.error(f"Error in cb_admin_master_bind_decision: {e}", exc_info=True)
            await call.answer("Не удалось подтвердить привязку. Попробуйте позже.", show_alert=True)


def _read_backup_size_kb(path: Path | None) -> float | None:
    if path is None or not path.exists():
        return None
    return path.stat().st_size / 1024


@admin_router.message(Command("backup"))
async def cmd_admin_backup(message: Message, state: FSMContext | None = None) -> None:
    if not is_private_chat_event(message):
        return
    if not message.from_user or not check_admin(message.from_user.id):
        return
    if state is not None:
        await state.clear()

    from core.backup import backup_sqlite_database, get_backup_stats

    status_msg = await message.answer(
        f"{tg_icon('clock')} Выполняю безопасный онлайн-снапшот базы данных SQLite...",
        parse_mode="HTML",
    )
    try:
        backup_file = await asyncio.to_thread(backup_sqlite_database)
        stats = await asyncio.to_thread(get_backup_stats)
        size_kb = await asyncio.to_thread(_read_backup_size_kb, backup_file)
    except Exception:
        await status_msg.edit_text("Ошибка при создании резервной копии базы данных.")
        return

    if backup_file is not None and size_kb is not None:
        lines = [
            "<b>РЕЗЕРВНОЕ КОПИРОВАНИЕ ЗАВЕРШЕНО</b>",
            "",
            f" ├ Создан файл: <code>{backup_file.name}</code>",
            f" ├ Размер копии: <b>{size_kb:.1f} КБ</b>",
            f" ├ Всего бэкапов в хранилище: <b>{stats['count']}/7</b>",
            f" └ Общий объём хранилища: <b>{stats['total_kb']:.1f} КБ</b>",
            "",
            "<i>Ротация активна: старые копии сверх лимита 7 удаляются автоматически.</i>",
        ]
        await status_msg.edit_text("\n".join(lines), parse_mode="HTML")
    else:
        await status_msg.edit_text("Ошибка при создании резервной копии базы данных.")
