import asyncio
import re
from datetime import date, timedelta

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from core.booking_service import (
    admin_reassign_booking,
    cancel_booking,
    complete_booking,
    confirm_booking,
)
from core.catalog_service import (
    get_blocked_intervals,
)
from core.config import get_salon_now, settings
from core.database import get_session
from core.logger import setup_logger
from core.models import Booking, Master
from handlers.admin_catalog import admin_catalog_router
from handlers.admin_manual_booking import admin_manual_booking_router
from handlers.master import master_router
from notifiers.booking_notifier import (
    notify_booking_cancelled,
    notify_booking_completed,
    notify_booking_confirmed,
    notify_booking_reassigned,
)
from notifiers.telegram_transport import sync_booking_messages
from ui.dashboards import (
    admin_booking_card,
    admin_schedule_dashboard,
)
from ui.formatters import escape
from ui.keyboards import (
    admin_booking_keyboard,
    admin_main_keyboard,
    admin_reassign_keyboard,
    admin_schedule_nav_keyboard,
)

logger = setup_logger("handlers.admin")
admin_router = Router(name="admin")

# Include sub-routers for master callbacks, catalog management, and manual booking FSM
admin_router.include_router(master_router)
admin_router.include_router(admin_catalog_router)
admin_router.include_router(admin_manual_booking_router)


def check_admin(user_id: int) -> bool:
    return settings.is_admin(user_id)


# ---------------------------------------------------------
# Main Admin Menu
# ---------------------------------------------------------

@admin_router.message(Command("admin"))
async def handle_cmd_admin(message: Message, state: FSMContext) -> None:
    if not check_admin(message.from_user.id):
        await message.answer("Доступ ограничен. Раздел только для администраторов и мастеров.")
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
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass


# ---------------------------------------------------------
# Schedule Navigation (Today, Tomorrow, Specific Date)
# ---------------------------------------------------------

async def _render_schedule_view(target_date: date) -> tuple[str, InlineKeyboardMarkup]:
    async with get_session() as session:
        res = await session.execute(
            select(Booking)
            .options(selectinload(Booking.master), selectinload(Booking.service))
            .where(Booking.booking_date == target_date)
            .order_by(Booking.start_time)
        )
        bookings = list(res.scalars().all())
        blocks = await get_blocked_intervals(session, target_date=target_date)

    text = admin_schedule_dashboard(bookings, target_date, blocks=blocks)
    kb = admin_schedule_nav_keyboard(target_date)
    return text, kb


@admin_router.message(Command("schedule"))
async def handle_cmd_schedule(message: Message, state: FSMContext | None = None) -> None:
    if not check_admin(message.from_user.id):
        await message.answer("Доступ ограничен.")
        return
    if state is not None:
        await state.clear()

    today = get_salon_now().date()
    text, kb = await _render_schedule_view(today)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_router.callback_query(F.data == "admin:schedule_today")
async def cb_schedule_today(call: CallbackQuery, state: FSMContext) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    await state.clear()
    await call.answer()
    today = get_salon_now().date()
    text, kb = await _render_schedule_view(today)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass


@admin_router.callback_query(F.data == "admin:schedule_tomorrow")
async def cb_schedule_tomorrow(call: CallbackQuery, state: FSMContext) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    await state.clear()
    await call.answer()
    tomorrow = get_salon_now().date() + timedelta(days=1)
    text, kb = await _render_schedule_view(tomorrow)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass


@admin_router.callback_query(F.data.startswith("admin:schedule_date:"))
async def cb_schedule_date(call: CallbackQuery, state: FSMContext) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    await state.clear()
    await call.answer()
    parts = call.data.split(":")
    try:
        target_date = date.fromisoformat(parts[2])
    except Exception:
        target_date = get_salon_now().date()

    text, kb = await _render_schedule_view(target_date)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass


# ---------------------------------------------------------
# Booking Cards & Actions (Confirm, Cancel, Complete)
# ---------------------------------------------------------

@admin_router.message(F.text.regexp(r"^/booking_(\d+)(?:@\w+)?$"))
async def handle_booking_id_cmd(message: Message, state: FSMContext | None = None) -> None:
    if not check_admin(message.from_user.id):
        await message.answer("Доступ ограничен.")
        return
    if state is not None:
        await state.clear()

    m = re.match(r"^/booking_(\d+)(?:@\w+)?$", message.text.strip())
    if not m:
        return
    booking_id = int(m.group(1))

    async with get_session() as session:
        res = await session.execute(
            select(Booking)
            .options(
                selectinload(Booking.client_user),
                selectinload(Booking.master),
                selectinload(Booking.service),
            )
            .where(Booking.id == booking_id)
        )
        b = res.scalar_one_or_none()

    if not b:
        await message.answer(f"Запись #{booking_id} не найдена.")
        return

    text = admin_booking_card(b)
    kb = admin_booking_keyboard(b.id, b.status, client_telegram_id=b.client_user.telegram_id if b.client_user else None)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_router.callback_query(F.data.startswith("admin_card:"))
async def cb_admin_card(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return

    parts = call.data.split(":")
    booking_id = int(parts[1])
    back_target = parts[2] if len(parts) > 2 else "today"
    async with get_session() as session:
        res = await session.execute(
            select(Booking)
            .options(
                selectinload(Booking.client_user),
                selectinload(Booking.master),
                selectinload(Booking.service),
            )
            .where(Booking.id == booking_id)
        )
        b = res.scalar_one_or_none()

    if not b:
        await call.answer("Запись не найдена", show_alert=True)
        return

    await call.answer()

    text = admin_booking_card(b)
    kb = admin_booking_keyboard(
        b.id,
        b.status,
        back_target=back_target,
        client_telegram_id=b.client_user.telegram_id if b.client_user else None,
    )
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass


@admin_router.callback_query(F.data.startswith("admin_confirm:"))
async def cb_admin_confirm(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return

    parts = call.data.split(":")
    booking_id = int(parts[1])
    back_target = parts[2] if len(parts) > 2 else "today"
    async with get_session() as session:
        try:
            booking = await confirm_booking(session, booking_id, call.from_user.id)
            just_confirmed = getattr(booking, "_just_confirmed", True)
            if call.bot and just_confirmed:
                await notify_booking_confirmed(
                    session,
                    call.bot,
                    booking,
                    sync_cards=False,
                    outbox_id=getattr(booking, "_outbox_id", None),
                )

            text = (
                f"<b>Заявка #{booking.id} подтверждена!</b>\n\n"
                f"{admin_booking_card(booking)}"
            )
            kb = admin_booking_keyboard(
                booking.id,
                booking.status,
                back_target=back_target,
                client_telegram_id=booking.client_user.telegram_id if booking.client_user else None,
            )
            try:
                await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            except TelegramBadRequest:
                pass
            if call.bot:
                await sync_booking_messages(session, call.bot, booking.id)
            await call.answer(
                "Запись подтверждена" if just_confirmed else "Запись уже была подтверждена",
                show_alert=False,
            )
        except Exception as e:
            logger.info(f"Confirm notice for booking #{booking_id}: {e}")
            await call.answer("Запись уже была подтверждена или обновлена", show_alert=False)


@admin_router.callback_query(F.data.startswith("admin_reassign:"))
async def cb_admin_reassign_select(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    parts = call.data.split(":")
    booking_id = int(parts[1])
    back_target = parts[2] if len(parts) > 2 else "today"

    async with get_session() as session:
        res = await session.execute(
            select(Master).where(Master.is_active.is_(True), Master.archived_at.is_(None)).order_by(Master.id)
        )
        masters = res.scalars().all()

    kb = admin_reassign_keyboard(booking_id, masters, back_target)
    text = f"<b>Переназначение записи #{booking_id}</b>\n\nВыберите мастера из списка:"
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    await call.answer()


@admin_router.callback_query(F.data.startswith("admin_assign:"))
async def cb_admin_assign(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return
    parts = call.data.split(":")
    booking_id = int(parts[1])
    new_master_id = int(parts[2])
    back_target = parts[3] if len(parts) > 3 else "today"
    async with get_session() as session:
        try:
            booking = await admin_reassign_booking(session, booking_id, new_master_id, call.from_user.id)

            if call.bot:
                await notify_booking_reassigned(
                    session,
                    call.bot,
                    booking,
                    outbox_id=getattr(booking, "_outbox_id", None),
                )

            m_name = booking.master.full_name if booking.master else "Мастер"
            await call.answer(f"Мастер {m_name[:80]} назначен!", show_alert=False)
            try:
                text = (
                    f"<b>Заявка #{booking.id} назначена мастеру {escape(m_name)}!</b>\n\n"
                    f"{admin_booking_card(booking)}"
                )
                kb = admin_booking_keyboard(
                    booking.id,
                    booking.status,
                    back_target,
                    booking.client_user.telegram_id if booking.client_user else None,
                )
                await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            except TelegramBadRequest:
                pass
        except (ValueError, LookupError) as e:
            await call.answer(str(e)[:180], show_alert=True)
        except Exception as e:
            logger.error(f"Error in cb_admin_assign: {e}", exc_info=True)
            await call.answer("Не удалось переназначить мастера. Попробуйте позже.", show_alert=True)


@admin_router.callback_query(F.data.startswith("admin_cancel:"))
async def cb_admin_cancel(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return

    parts = call.data.split(":")
    booking_id = int(parts[1])
    back_target = parts[2] if len(parts) > 2 else "today"
    async with get_session() as session:
        try:
            booking = await cancel_booking(
                session=session,
                booking_id=booking_id,
                actor_telegram_id=call.from_user.id,
                is_admin_action=True,
            )
            if call.bot:
                await notify_booking_cancelled(
                    session,
                    call.bot,
                    booking,
                    actor_role="admin",
                    sync_cards=False,
                    outbox_id=getattr(booking, "_outbox_id", None),
                )

            text = (
                f"<b>Заявка #{booking.id} отменена</b>\n\n"
                f"{admin_booking_card(booking)}"
            )
            kb = admin_booking_keyboard(
                booking.id,
                booking.status,
                back_target=back_target,
                client_telegram_id=booking.client_user.telegram_id if booking.client_user else None,
            )
            try:
                await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            except TelegramBadRequest:
                pass
            if call.bot:
                await sync_booking_messages(session, call.bot, booking.id)
            await call.answer("Запись отменена")
        except (ValueError, LookupError) as e:
            await call.answer(str(e)[:180], show_alert=True)
        except Exception as e:
            logger.error(f"Error in cb_admin_cancel: {e}", exc_info=True)
            await call.answer("Не удалось отменить запись. Попробуйте позже.", show_alert=True)


@admin_router.callback_query(F.data.startswith("admin_complete:"))
async def cb_admin_complete(call: CallbackQuery) -> None:
    if not check_admin(call.from_user.id):
        await call.answer("Доступ ограничен", show_alert=True)
        return

    parts = call.data.split(":")
    booking_id = int(parts[1])
    back_target = parts[2] if len(parts) > 2 else "today"
    async with get_session() as session:
        try:
            booking = await complete_booking(session, booking_id, call.from_user.id)
            text = (
                f"<b>Визит #{booking.id} успешно завершён и оплачен!</b>\n\n"
                f"{admin_booking_card(booking)}"
            )
            kb = admin_booking_keyboard(
                booking.id,
                booking.status,
                back_target=back_target,
                client_telegram_id=booking.client_user.telegram_id if booking.client_user else None,
            )
            try:
                await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            except TelegramBadRequest:
                pass
            if call.bot:
                await notify_booking_completed(
                    session,
                    call.bot,
                    booking,
                    sync_cards=True,
                    outbox_id=getattr(booking, "_outbox_id", None),
                )
            await call.answer("Визит завершён и оплачен")
        except (ValueError, LookupError) as e:
            await call.answer(str(e)[:180], show_alert=True)
        except Exception as e:
            logger.error(f"Error in cb_admin_complete: {e}", exc_info=True)
            await call.answer("Не удалось завершить запись. Попробуйте позже.", show_alert=True)


@admin_router.message(Command("backup"))
async def cmd_admin_backup(message: Message, state: FSMContext | None = None) -> None:
    if not check_admin(message.from_user.id):
        return
    if state is not None:
        await state.clear()

    from core.backup import backup_sqlite_database, get_backup_stats

    status_msg = await message.answer("🔄 Выполняю безопасный онлайн-снапшот базы данных SQLite...")
    backup_file = await asyncio.to_thread(backup_sqlite_database)
    stats = await asyncio.to_thread(get_backup_stats)

    if backup_file and backup_file.exists():
        size_kb = backup_file.stat().st_size / 1024
        lines = [
            "<b>💾 РЕЗЕРВНОЕ КОПИРОВАНИЕ ЗАВЕРШЕНО</b>",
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
        await status_msg.edit_text("❌ Ошибка при создании резервной копии базы данных.")
