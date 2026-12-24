from __future__ import annotations

import asyncio
import signal
import sys
from collections.abc import Callable, Sequence
from typing import Any

import uvicorn
from aiogram import Bot, Dispatcher, Router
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
    from notifiers.assignment_notifiers import dispatch_expired_booking_notifications
    from notifiers.outbox_worker import process_notification_outbox
    while not stop_event.is_set():
        active_bot = bot if bot is not None else getattr(app.state, "bot", None)
        try:
            async with get_session() as session:
                await process_expired_bookings(
                    session,
                    active_bot,
                    notification_dispatcher=dispatch_expired_booking_notifications,
                )
                if active_bot:
                    await process_notification_outbox(session, active_bot)
        except Exception as e:
            logger.error(f"Error in booking watchdog loop: {e}", exc_info=True)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=30.0)
        except TimeoutError:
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


def _record_get_updates_failure(
    state: dict[str, Any],
    target_app: Any,
    threshold: int,
) -> None:
    state["failures"] += 1
    if state["failures"] >= threshold and not state["shutting_down"]:
        target_app.state.telegram_ready = False
        logger.warning(
            f"Telegram polling connection failed {state['failures']} times in a row; marking readiness False."
        )


def _record_get_updates_success(
    state: dict[str, Any],
    target_app: Any,
    threshold: int,
) -> None:
    was_degraded = state["failures"] >= threshold or not getattr(target_app.state, "telegram_ready", False)
    state["failures"] = 0
    if not state["shutting_down"]:
        target_app.state.telegram_ready = True
        if was_degraded:
            logger.info("Telegram polling connection restored; readiness True.")


def _wrap_bot_session(
    bot_obj: Any,
    state: dict[str, Any],
    target_app: Any,
    threshold: int,
) -> None:
    session = getattr(bot_obj, "session", None)
    if session is None:
        return
    orig_make_request = getattr(session, "make_request", None)
    if not callable(orig_make_request) or getattr(session, "_nail_readiness_wrapped", False):
        return

    # Mirror aiogram session.make_request signature, which accepts timeout explicitly.
    async def _tracked_make_request(req_bot: Any, method: Any, timeout: int | None = None) -> Any:  # noqa: ASYNC109
        is_get_updates = getattr(method, "__api_method__", None) == "getUpdates"
        try:
            result = await orig_make_request(req_bot, method, timeout=timeout)
        except Exception:
            if is_get_updates:
                _record_get_updates_failure(state, target_app, threshold)
            raise
        if is_get_updates:
            _record_get_updates_success(state, target_app, threshold)
        return result

    session.make_request = _tracked_make_request
    session._nail_readiness_wrapped = True
    state["wrapped_sessions"].append((session, orig_make_request))


def _restore_wrapped_sessions(wrapped_sessions: list[tuple[Any, Any]]) -> None:
    for session, orig_make_request in wrapped_sessions:
        try:
            session.make_request = orig_make_request
            if hasattr(session, "_nail_readiness_wrapped"):
                delattr(session, "_nail_readiness_wrapped")
        except Exception as err:
            logger.debug(f"Could not restore wrapped bot session: {err}")
    wrapped_sessions.clear()


def attach_telegram_readiness_hooks(
    dp: Dispatcher,
    target_app: Any,
    *,
    failure_threshold: int = 3,
) -> Callable[[asyncio.Task[Any]], None]:
    """Bind Dispatcher lifecycle and GetUpdates transport health to app.state.telegram_ready."""
    state: dict[str, Any] = {
        "failures": 0,
        "shutting_down": False,
        "wrapped_sessions": [],
    }
    threshold = max(1, int(failure_threshold))

    async def _on_startup(*_args: Any, **kwargs: Any) -> None:
        state["failures"] = 0
        state["shutting_down"] = False
        bots_arg = kwargs.get("bots")
        if bots_arg:
            for item in bots_arg:
                _wrap_bot_session(item, state, target_app, threshold)
        elif kwargs.get("bot") is not None:
            _wrap_bot_session(kwargs["bot"], state, target_app, threshold)
        target_app.state.telegram_ready = True
        logger.info("Telegram Bot polling confirmed ready.")

    async def _on_shutdown(*_args: Any, **_kwargs: Any) -> None:
        state["shutting_down"] = True
        target_app.state.telegram_ready = False
        _restore_wrapped_sessions(state["wrapped_sessions"])

    def _on_polling_done(_task: asyncio.Task[Any]) -> None:
        state["shutting_down"] = True
        target_app.state.telegram_ready = False

    dp.startup.register(_on_startup)
    dp.shutdown.register(_on_shutdown)
    return _on_polling_done


async def _cleanup_failed_candidate_bot(
    candidate_bot: Bot | None,
    target_app: Any,
    *,
    reason: str = "",
) -> None:
    if candidate_bot is not None:
        try:
            await candidate_bot.session.close()
        except Exception as close_err:
            suffix = f" on {reason}" if reason else ""
            logger.warning(f"Error closing candidate bot session{suffix}: {close_err}")
    target_app.state.bot = None
    target_app.state.telegram_ready = False


async def _wait_retry_backoff(stop_event: asyncio.Event | None, delay: float) -> bool:
    """Sleep for retry backoff or return True if stop_event fired."""
    if stop_event is None:
        await asyncio.sleep(delay)
        return False
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=delay)
        return True
    except TimeoutError:
        return False


async def start_telegram_polling_with_retry(
    target_app: Any,
    bot_token: str,
    *,
    stop_event: asyncio.Event | None = None,
    max_attempts: int = 4,
    base_retry_delay: float = 2.0,
    bot_factory: Callable[[str], Bot] = Bot,
    dispatcher_factory: Callable[[], Dispatcher] = Dispatcher,
    commands_setup: Callable[[Bot], Any] | None = None,
    routers: Sequence[Router] | None = None,
) -> tuple[Bot | None, Dispatcher | None, asyncio.Task[Any] | None]:
    """Connect to Telegram with bounded exponential backoff, or raise if unreachable."""
    attempts = max(1, int(max_attempts))
    setup_cmds = commands_setup or setup_bot_commands
    attach_routers = (client_router, admin_router) if routers is None else routers
    last_err: Exception | None = None

    for attempt in range(1, attempts + 1):
        if stop_event is not None and stop_event.is_set():
            return None, None, None
        candidate_bot: Bot | None = None
        try:
            candidate_bot = bot_factory(bot_token)
            await candidate_bot.get_me()
            target_app.state.bot = candidate_bot
            dp = dispatcher_factory()
            for router in attach_routers:
                dp.include_router(router)
            on_polling_done = attach_telegram_readiness_hooks(dp, target_app)

            await setup_cmds(candidate_bot)
            logger.info("Starting Telegram Bot long-polling...")
            bot_task = asyncio.create_task(
                dp.start_polling(
                    candidate_bot,
                    allowed_updates=["message", "callback_query"],
                    handle_signals=False,
                    close_bot_session=False,
                )
            )
            bot_task.add_done_callback(on_polling_done)
            return candidate_bot, dp, bot_task
        except asyncio.CancelledError:
            await _cleanup_failed_candidate_bot(candidate_bot, target_app, reason="cancel")
            raise
        except Exception as bot_err:
            last_err = bot_err
            await _cleanup_failed_candidate_bot(candidate_bot, target_app)
            logger.error(
                f"Failed to start Telegram Bot polling (attempt {attempt}/{attempts}): {bot_err}"
            )
            if attempt < attempts and await _wait_retry_backoff(
                stop_event, base_retry_delay * (2 ** (attempt - 1))
            ):
                return None, None, None

    raise RuntimeError(
        f"Failed to start Telegram Bot polling after {attempts} attempts: {last_err}"
    )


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


def _start_uvicorn_server() -> tuple[uvicorn.Server, asyncio.Task[Any]]:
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
    return server, asyncio.create_task(run_server(server))


async def _start_bot_if_configured(
    stop_event: asyncio.Event,
) -> tuple[Bot | None, Dispatcher | None, asyncio.Task[Any] | None, bool]:
    is_dummy_token = settings.dev_mode or not is_configured_bot_token(settings.bot_token)
    app.state.bot = None
    app.state.telegram_ready = None if settings.dev_mode else False

    if is_dummy_token:
        logger.warning(
            "Demo BOT_TOKEN detected in .env. "
            f"Running in standalone Local Web / Mini App mode (http://{settings.host}:{settings.port}). "
            "To connect live Telegram, specify a real token from @BotFather in .env"
        )
        return None, None, None, False

    try:
        bot, dp, bot_task = await start_telegram_polling_with_retry(
            app,
            settings.bot_token,
            stop_event=stop_event,
        )
        return bot, dp, bot_task, False
    except Exception as bot_err:
        logger.critical(f"Telegram startup aborted without polling: {bot_err}")
        app.state.bot = None
        app.state.telegram_ready = False
        return None, None, None, True


async def _await_core_tasks(core_tasks: list[asyncio.Task[Any]]) -> bool:
    has_critical_error = False
    try:
        done, _pending = await asyncio.wait(core_tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if not task.cancelled() and task.exception():
                err = task.exception()
                logger.critical(f"Critical task failure in core task: {err}", exc_info=err)
                has_critical_error = True
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    return has_critical_error


async def _shutdown_services(
    server: uvicorn.Server,
    server_task: asyncio.Task[Any],
    all_tasks: list[asyncio.Task[Any]],
    bot: Bot | None,
    stop_event: asyncio.Event,
) -> None:
    logger.info("Shutting down services...")
    stop_event.set()
    if not settings.dev_mode:
        app.state.telegram_ready = False
    app.state.bot = None
    server.should_exit = True
    if not server_task.done():
        try:
            await asyncio.wait_for(asyncio.shield(server_task), timeout=5.0)
        except TimeoutError:
            logger.warning("Timed out waiting for web server shutdown; cancelling remaining tasks.")
        except Exception as server_err:
            logger.warning(f"Error waiting for web server shutdown: {server_err}")
    for task in all_tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*all_tasks, return_exceptions=True)
    if bot:
        try:
            await bot.session.close()
        except Exception as close_err:
            logger.warning(f"Error closing bot session: {close_err}")
    from core.backup import BACKUP_IO_LOCK

    # Ensure any in-flight backup worker thread finishes reading SQLite before close_db()
    await asyncio.to_thread(BACKUP_IO_LOCK.acquire)
    BACKUP_IO_LOCK.release()
    await close_db()
    lock.release()


async def main() -> None:
    init_config()
    if not lock.acquire():
        logger.error("Another instance of nail-booking-bot is already running. Exiting.")
        sys.exit(0)

    stop_event = asyncio.Event()

    def _on_shutdown_signal() -> None:
        logger.info("Shutdown signal received. Finalizing gracefully...")
        stop_event.set()

    _register_shutdown_signals(asyncio.get_running_loop(), _on_shutdown_signal)

    server, server_task = _start_uvicorn_server()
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

    bot, _dp, bot_task, startup_failed = await _start_bot_if_configured(stop_event)

    stop_task = asyncio.create_task(stop_event.wait())
    watchdog_task = asyncio.create_task(booking_watchdog_loop(bot, stop_event))
    backup_task = None if is_local_preview_enabled() else asyncio.create_task(database_backup_loop(stop_event))
    core_tasks: list[asyncio.Task[Any]] = [server_task, stop_task]
    if bot_task:
        core_tasks.append(bot_task)
    all_tasks = core_tasks + [watchdog_task] + ([backup_task] if backup_task else [])

    has_critical_error = startup_failed
    try:
        if not startup_failed and not stop_event.is_set():
            has_critical_error = await _await_core_tasks(core_tasks)
    finally:
        await _shutdown_services(server, server_task, all_tasks, bot, stop_event)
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
