import asyncio
import signal
import sys
from typing import Any, Callable

import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

from api.app import app, db_ready_event
from core.backup import database_backup_loop
from core.config import init_config, is_configured_bot_token, is_local_preview_enabled, settings
from core.database import close_db
from core.lock import SingleInstanceLock
from core.logger import setup_logger
from handlers.admin import admin_router
from handlers.client import client_router

logger = setup_logger("main")
lock = SingleInstanceLock()


async def setup_bot_commands(bot: Bot) -> None:
    client_commands = [
        BotCommand(command="start", description="Главное меню студии"),
        BotCommand(command="book", description="Онлайн-запись в Mini App"),
        BotCommand(command="bookings", description="Мои записи"),
        BotCommand(command="services", description="Прайс-лист и каталог"),
        BotCommand(command="about", description="О студии"),
        BotCommand(command="contact", description="Контакты и адрес"),
    ]
    admin_commands = client_commands + [
        BotCommand(command="admin", description="Панель администратора"),
        BotCommand(command="schedule", description="Расписание студии"),
        BotCommand(command="services_admin", description="Управление прайсом"),
        BotCommand(command="block", description="Заблокировать интервал мастера"),
        BotCommand(command="unblock", description="Снять блокировки"),
        BotCommand(command="manual_book", description="Записать клиента"),
        BotCommand(command="backup", description="Резервное копирование БД"),
    ]
    try:
        # Default scope for all normal users / clients
        await bot.set_my_commands(client_commands, scope=BotCommandScopeDefault())
        # Personal scope for studio administrators / managers
        for admin_id in settings.admin_telegram_ids:
            try:
                await bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=admin_id))
            except Exception as scope_err:
                logger.warning(f"Could not register personal admin scope for {admin_id}: {scope_err}")
        logger.info("Successfully registered scoped commands via setMyCommands")
    except Exception as e:
        logger.warning(f"Could not register commands via setMyCommands (offline/mock token): {e}")


async def run_server(server: uvicorn.Server) -> None:
    logger.info(f"FastAPI + Mini App server running at http://{settings.host}:{settings.port}")
    await server.serve()


async def booking_watchdog_loop(bot: Bot | None, stop_event: asyncio.Event) -> None:
    logger.info("Starting booking watchdog background task (interval=30s)...")
    from core.booking_expiration_service import process_expired_bookings
    from core.database import get_session
    from notifiers.outbox_worker import process_notification_outbox
    while not stop_event.is_set():
        try:
            async with get_session() as session:
                await process_expired_bookings(session, bot)
                if bot:
                    await process_notification_outbox(session, bot)
        except Exception as e:
            logger.error(f"Error in booking watchdog loop: {e}", exc_info=True)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=30.0)
        except asyncio.TimeoutError:
            pass


def _register_shutdown_signals(
    loop: asyncio.AbstractEventLoop,
    on_signal: Callable[[], None],
) -> None:
    """Register OS shutdown handlers, including SIGBREAK for Windows launcher stops."""
    if sys.platform == "win32":
        sigbreak = getattr(signal, "SIGBREAK", None)
        if sigbreak is not None:
            def _win_sigbreak_handler(_signum: int, _frame: Any) -> None:
                loop.call_soon_threadsafe(on_signal)

            signal.signal(sigbreak, _win_sigbreak_handler)
    else:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, on_signal)


def attach_telegram_readiness_hooks(
    dp: Dispatcher,
    target_app: Any,
) -> Callable[[asyncio.Task[Any]], None]:
    """Bind Dispatcher startup/shutdown lifecycle and task completion to app.state.telegram_ready."""

    async def _on_startup(*_args: Any, **_kwargs: Any) -> None:
        target_app.state.telegram_ready = True
        logger.info("Telegram Bot polling confirmed ready.")

    async def _on_shutdown(*_args: Any, **_kwargs: Any) -> None:
        target_app.state.telegram_ready = False

    def _on_polling_done(_task: asyncio.Task[Any]) -> None:
        target_app.state.telegram_ready = False

    dp.startup.register(_on_startup)
    dp.shutdown.register(_on_shutdown)
    return _on_polling_done


async def wait_for_db_ready(
    server_task: asyncio.Task[Any],
    ready_event: asyncio.Event,
) -> bool:
    """Wait until lifespan initializes the DB or fail fast if the web server exits early."""
    if ready_event.is_set():
        return True
    ready_waiter = asyncio.create_task(ready_event.wait())
    try:
        await asyncio.wait(
            [server_task, ready_waiter],
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        if not ready_waiter.done():
            ready_waiter.cancel()
            try:
                await ready_waiter
            except asyncio.CancelledError:
                pass
    return ready_event.is_set() and not server_task.done()


async def main() -> None:
    init_config()

    # 1. Single Instance Check
    if not lock.acquire():
        logger.error("Another instance of nail-booking-bot is already running. Exiting.")
        sys.exit(0)

    # 2. Setup Uvicorn Server config (DB initialized in app lifespan)
    app.state.bot = None
    app.state.telegram_ready = None if settings.dev_mode else False
    db_ready_event.clear()
    config = uvicorn.Config(
        app=app,
        host=settings.host,
        port=settings.port,
        log_level="info",
        access_log=False,
    )
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(run_server(server))

    if not await wait_for_db_ready(server_task, db_ready_event):
        if server_task.done() and not server_task.cancelled() and server_task.exception():
            logger.critical(
                "Web server stopped before database initialization completed",
                exc_info=server_task.exception(),
            )
        else:
            logger.critical("Web server stopped before database initialization completed.")
        lock.release()
        sys.exit(1)

    # 4. Check Bot Token & Start Polling
    bot_task = None
    bot = None
    dp = None

    is_dummy_token = settings.dev_mode or not is_configured_bot_token(settings.bot_token)
    app.state.bot = None
    app.state.telegram_ready = None if settings.dev_mode else False

    if is_dummy_token:
        logger.warning(
            "Demo BOT_TOKEN detected in .env. "
            "Running in standalone Local Web / Mini App mode (http://127.0.0.1:8080). "
            "To connect live Telegram, specify a real token from @BotFather in .env"
        )
    else:
        try:
            bot = Bot(token=settings.bot_token)
            await bot.get_me()
            app.state.bot = bot
            dp = Dispatcher()
            dp.include_router(client_router)
            dp.include_router(admin_router)
            on_polling_done = attach_telegram_readiness_hooks(dp, app)

            await setup_bot_commands(bot)
            logger.info("Starting Telegram Bot long-polling...")
            bot_task = asyncio.create_task(
                dp.start_polling(
                    bot,
                    allowed_updates=["message", "callback_query"],
                    handle_signals=False,
                    close_bot_session=False,
                )
            )
            bot_task.add_done_callback(on_polling_done)
        except Exception as bot_err:
            if bot is not None:
                try:
                    await bot.session.close()
                except Exception:
                    pass
                bot = None
            app.state.bot = None
            app.state.telegram_ready = False
            logger.error(f"Failed to start Telegram Bot polling: {bot_err}")

    # 5. Handle Shutdown Signals
    stop_event = asyncio.Event()

    def _signal_handler():
        logger.info("Shutdown signal received. Finalizing gracefully...")
        stop_event.set()

    _register_shutdown_signals(asyncio.get_running_loop(), _signal_handler)

    stop_task = asyncio.create_task(stop_event.wait())
    watchdog_task = asyncio.create_task(booking_watchdog_loop(bot, stop_event))
    backup_task = None if is_local_preview_enabled() else asyncio.create_task(database_backup_loop(stop_event))
    core_tasks = [server_task, stop_task]
    if bot_task:
        core_tasks.append(bot_task)
    all_tasks = core_tasks + [watchdog_task] + ([backup_task] if backup_task else [])

    has_critical_error = False
    try:
        done, pending = await asyncio.wait(
            core_tasks,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in done:
            if not t.cancelled() and t.exception():
                err = t.exception()
                logger.critical(f"Critical task failure in core task: {err}", exc_info=err)
                has_critical_error = True
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        logger.info("Shutting down services...")
        stop_event.set()
        if not settings.dev_mode:
            app.state.telegram_ready = False
        app.state.bot = None
        server.should_exit = True
        if not server_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(server_task), timeout=5.0)
            except (asyncio.TimeoutError, Exception):
                pass
        for t in all_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
        if bot:
            try:
                await bot.session.close()
            except Exception as close_err:
                logger.warning(f"Error closing bot session: {close_err}")
        await close_db()
        lock.release()
        if has_critical_error:
            logger.error("Nail Booking Bot terminated due to critical error.")
            sys.exit(1)
        logger.info("Nail Booking Bot stopped cleanly.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    finally:
        lock.release()
