from __future__ import annotations

import math
import sys
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.catalog_service import (
    get_all_services,
    get_service_by_id,
    toggle_service_active,
    update_service_price,
)
from core.config import settings
from core.database import get_session
from core.logger import setup_logger
from core.models import Service
from handlers.telegram_utils import parse_callback_int, safe_edit_text
from ui.formatters import escape, format_money
from ui.keyboards_admin import admin_service_item_keyboard, admin_services_keyboard

logger = setup_logger("handlers.admin_services")
admin_services_router = Router(name="admin_services")

_DEFAULT_GET_SESSION = get_session


class CatalogAdminStates(StatesGroup):
    waiting_service_price = State()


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


def _parse_positive_price(raw_text: str) -> float:
    val = raw_text.strip().replace(" ", "").replace(",", ".")
    new_price = float(val)
    if math.isnan(new_price) or math.isinf(new_price) or new_price <= 0:
        raise ValueError("Price must be a finite positive number")
    return new_price


@admin_services_router.message(Command("services_admin"))
@admin_services_router.callback_query(F.data == "admin:services")
@admin_services_router.callback_query(F.data.regexp(r"^admin:services:\d+$"))
async def handle_services_admin(event: Message | CallbackQuery, state: FSMContext) -> None:
    if not event.from_user:
        return
    if not check_admin(event.from_user.id):
        if isinstance(event, CallbackQuery):
            await event.answer("Доступ ограничен", show_alert=True)
        else:
            await event.answer("Доступ ограничен.")
        return

    await state.clear()
    if isinstance(event, CallbackQuery):
        await event.answer()

    async with _open_session() as session:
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


@admin_services_router.callback_query(F.data.startswith("admin_srv:"))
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

    async with _open_session() as session:
        s = await get_service_by_id(session, service_id)

    if not s:
        await call.answer("Услуга не найдена", show_alert=True)
        return

    await call.answer()
    text, kb = _render_service_card(s)
    await safe_edit_text(call.message, text, reply_markup=kb)


@admin_services_router.callback_query(F.data.startswith("admin_srv_toggle:"))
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
        async with _open_session() as session:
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
    async with _open_session() as session:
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


@admin_services_router.callback_query(F.data.startswith("admin_srv_price:"))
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
    async with _open_session() as session:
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


@admin_services_router.message(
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

    try:
        new_price = _parse_positive_price(message.text)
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

    async with _open_session() as session:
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
