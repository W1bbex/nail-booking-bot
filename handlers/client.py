from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import desc, select
from sqlalchemy.orm import selectinload

from core.booking_service import cancel_booking
from core.config import settings
from core.database import get_session
from core.logger import setup_logger
from core.models import Booking, Master, Service, User
from notifiers.booking_notifier import (
    notify_booking_cancelled,
    notify_client_accepted_any_master,
)
from ui.dashboards import (
    about_dashboard,
    contact_dashboard,
    my_bookings_dashboard,
    notification_booking_cancelled,
    services_dashboard,
    start_dashboard,
)
from ui.keyboards import (
    back_to_menu_keyboard,
    client_cancel_confirmation_keyboard,
    client_main_keyboard,
    client_my_bookings_keyboard,
)

logger = setup_logger("handlers.client")
client_router = Router(name="client")


async def _build_start_text(user_id: int, username: str | None) -> str:
    is_admin = settings.is_admin(user_id)
    bound_master = None
    async with get_session() as session:
        if username:
            from core.catalog_service import bind_master_by_telegram
            bound_master = await bind_master_by_telegram(
                session=session,
                telegram_id=user_id,
                username=username,
            )
        if not bound_master:
            res = await session.execute(
                select(Master).where(
                    Master.telegram_id == user_id,
                    Master.archived_at.is_(None),
                ).order_by(Master.id.desc())
            )
            bound_master = res.scalars().first()

    if bound_master and is_admin:
        from ui.dashboards import master_start_dashboard
        return f"{start_dashboard(is_admin=True)}\n\n{master_start_dashboard(bound_master.full_name)}"
    if bound_master:
        from ui.dashboards import master_start_dashboard
        return master_start_dashboard(bound_master.full_name)
    return start_dashboard(is_admin=is_admin)


@client_router.message(CommandStart())
async def handle_start(message: Message, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    is_admin = settings.is_admin(message.from_user.id)
    text = await _build_start_text(
        message.from_user.id,
        message.from_user.username if message.from_user else None,
    )
    kb = client_main_keyboard(is_admin=is_admin)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@client_router.message(Command("book"))
async def handle_cmd_book(message: Message, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    is_admin = settings.is_admin(message.from_user.id)
    text = (
        "<b>ОНЛАЙН-ЗАПИСЬ В NAIL ATELIER</b>\n\n"
        "Нажмите кнопку ниже, чтобы запустить интерактивное приложение записи:\n"
        " ├ Выберите услугу и мастера\n"
        " ├ Подберите удобный день и свободный слот\n"
        " └ Подтвердите запись в один клик"
    )
    kb = client_main_keyboard(is_admin=is_admin)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@client_router.message(Command("bookings"))
async def handle_cmd_bookings(message: Message, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    async with get_session() as session:
        user = (await session.execute(
            select(User).where(User.telegram_id == message.from_user.id)
        )).scalar_one_or_none()
        bookings = []
        if user:
            res = await session.execute(
                select(Booking)
                .options(selectinload(Booking.service), selectinload(Booking.master))
                .where(Booking.client_user_id == user.id)
                .order_by(desc(Booking.booking_date), desc(Booking.start_time))
            )
            bookings = list(res.scalars().all())

    text = my_bookings_dashboard(bookings)
    kb = client_my_bookings_keyboard(bookings)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@client_router.message(Command("services"))
async def handle_cmd_services(message: Message, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    async with get_session() as session:
        res = await session.execute(
            select(Service)
            .where(Service.is_active.is_(True), Service.archived_at.is_(None))
            .order_by(Service.category, Service.price)
        )
        services = list(res.scalars().all())

    text = services_dashboard(services)
    kb = back_to_menu_keyboard()
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@client_router.message(Command("about"))
async def handle_cmd_about(message: Message, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    text = about_dashboard()
    kb = back_to_menu_keyboard()
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@client_router.message(Command("contact"))
async def handle_cmd_contact(message: Message, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    text = contact_dashboard()
    kb = back_to_menu_keyboard()
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


# --- Callbacks ---

@client_router.callback_query(F.data == "nav:main")
async def cb_main_menu(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    is_admin = settings.is_admin(call.from_user.id)
    text = await _build_start_text(
        call.from_user.id,
        call.from_user.username if call.from_user else None,
    )
    kb = client_main_keyboard(is_admin=is_admin)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await call.answer()


@client_router.callback_query(F.data == "nav:my_bookings")
async def cb_my_bookings(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    async with get_session() as session:
        user = (await session.execute(
            select(User).where(User.telegram_id == call.from_user.id)
        )).scalar_one_or_none()
        bookings = []
        if user:
            res = await session.execute(
                select(Booking)
                .options(selectinload(Booking.service), selectinload(Booking.master))
                .where(Booking.client_user_id == user.id)
                .order_by(desc(Booking.booking_date), desc(Booking.start_time))
            )
            bookings = list(res.scalars().all())

    text = my_bookings_dashboard(bookings)
    kb = client_my_bookings_keyboard(bookings)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await call.answer()


@client_router.callback_query(F.data == "nav:services")
async def cb_services(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    async with get_session() as session:
        res = await session.execute(
            select(Service)
            .where(Service.is_active.is_(True), Service.archived_at.is_(None))
            .order_by(Service.category, Service.price)
        )
        services = list(res.scalars().all())

    text = services_dashboard(services)
    kb = back_to_menu_keyboard()
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await call.answer()


@client_router.callback_query(F.data == "nav:about")
async def cb_about(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    text = about_dashboard()
    kb = back_to_menu_keyboard()
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await call.answer()


@client_router.callback_query(F.data == "nav:contact")
async def cb_contact(call: CallbackQuery, state: FSMContext | None = None) -> None:
    if state is not None:
        await state.clear()
    text = contact_dashboard()
    kb = back_to_menu_keyboard()
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await call.answer()


@client_router.callback_query(F.data.regexp(r"^client_cancel:\d+$"))
async def cb_client_cancel(call: CallbackQuery) -> None:
    booking_id = int(call.data.split(":")[1])
    try:
        await call.message.edit_text(
            f"<b>Отменить запись #{booking_id}?</b>\n\nДействие освободит выбранное время для других клиентов.",
            reply_markup=client_cancel_confirmation_keyboard(booking_id),
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass
    await call.answer()


@client_router.callback_query(F.data.regexp(r"^client_cancel:\d+:confirm$"))
async def cb_client_cancel_confirm(call: CallbackQuery) -> None:
    booking_id = int(call.data.split(":")[1])
    async with get_session() as session:
        try:
            booking = await cancel_booking(
                session=session,
                booking_id=booking_id,
                actor_telegram_id=call.from_user.id,
                is_admin_action=False,
                outbox_payload={
                    "actor_role": "client",
                    "alert_admins": True,
                    "alert_client": False,
                    "sync_cards": True,
                },
            )

            if call.bot:
                await notify_booking_cancelled(
                    session,
                    call.bot,
                    booking,
                    actor_role="client",
                    alert_admins=True,
                    alert_client=False,
                    outbox_id=getattr(booking, "_outbox_id", None),
                )

            text = (
                f"<b>Запись #{booking.id} успешно отменена</b>\n\n"
                f"{notification_booking_cancelled(booking, 'client')}"
            )
            kb = back_to_menu_keyboard()
            try:
                await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            except TelegramBadRequest:
                pass
            await call.answer("Запись отменена")
        except (ValueError, LookupError) as val_err:
            if "уже была отменена" in str(val_err).lower():
                await call.answer("Запись уже отменена")
                try:
                    await call.message.edit_text(
                        f"<b>Запись #{booking_id} уже была отменена ранее.</b>",
                        reply_markup=back_to_menu_keyboard(),
                        parse_mode="HTML",
                    )
                except TelegramBadRequest:
                    pass
                return
            await call.answer(str(val_err)[:180], show_alert=True)
        except Exception as e:
            logger.error(f"Error in cb_client_cancel_confirm: {e}", exc_info=True)
            await call.answer("Не удалось отменить запись. Попробуйте позже.", show_alert=True)


@client_router.callback_query(F.data.startswith("client_accept_any:"))
async def cb_client_accept_any(call: CallbackQuery) -> None:
    parts = call.data.split(":")
    booking_id = int(parts[1])
    async with get_session() as session:
        from core.booking_service import client_accept_any_master
        try:
            ok, msg, booking = await client_accept_any_master(session, booking_id, call.from_user.id)
            if not ok or not booking:
                await call.answer(msg[:180], show_alert=True)
                return
            if call.bot:
                await notify_client_accepted_any_master(
                    session,
                    call.bot,
                    booking,
                    outbox_id=getattr(booking, "_outbox_id", None),
                )
            try:
                await call.message.edit_text(
                    f"<b>Заявка #{booking.id}</b>\n\n"
                    f"Мы ищем для вас свободного мастера. Как только мастер подтвердит визит, вам придёт уведомление!",
                    reply_markup=back_to_menu_keyboard(),
                    parse_mode="HTML",
                )
            except TelegramBadRequest:
                pass
            await call.answer("Ищем свободного мастера...")
        except Exception as e:
            logger.error(f"Error in cb_client_accept_any: {e}", exc_info=True)
            await call.answer("Не удалось запустить поиск мастера. Попробуйте позже.", show_alert=True)

