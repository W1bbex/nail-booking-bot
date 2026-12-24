"""Behavioral tests for bot.py lifecycle helpers, polling retry, and graceful shutdown."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot as bot_module
from core.config import settings


@pytest.mark.asyncio
async def test_setup_bot_commands_registers_client_and_admin_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "admin_telegram_ids", [111, 222])
    fake_bot = SimpleNamespace(set_my_commands=AsyncMock())

    await bot_module.setup_bot_commands(fake_bot)  # type: ignore[arg-type]
    # 1 default scope + 2 per-admin scopes
    assert fake_bot.set_my_commands.await_count == 3

    # Personal scope failure does not abort overall registration
    fake_bot.set_my_commands = AsyncMock(side_effect=[None, RuntimeError("blocked"), None])
    await bot_module.setup_bot_commands(fake_bot)  # type: ignore[arg-type]
    assert fake_bot.set_my_commands.await_count == 3


@pytest.mark.asyncio
async def test_start_telegram_polling_retries_and_honors_stop_event() -> None:
    target_app = SimpleNamespace(state=SimpleNamespace(bot=None, telegram_ready=None))
    attempts = 0

    def failing_factory(_token: str) -> object:
        nonlocal attempts
        attempts += 1
        return SimpleNamespace(
            get_me=AsyncMock(side_effect=RuntimeError("network down")),
            session=SimpleNamespace(close=AsyncMock()),
        )

    # Stop event already set short-circuits immediately
    stopped = asyncio.Event()
    stopped.set()
    res = await bot_module.start_telegram_polling_with_retry(
        target_app,
        "123:real_token",
        stop_event=stopped,
        bot_factory=failing_factory,  # type: ignore[arg-type]
    )
    assert res == (None, None, None)
    assert attempts == 0

    # Exhausting attempts raises RuntimeError and resets readiness
    with pytest.raises(RuntimeError, match="after 2 attempts"):
        await bot_module.start_telegram_polling_with_retry(
            target_app,
            "123:real_token",
            max_attempts=2,
            base_retry_delay=0.01,
            bot_factory=failing_factory,  # type: ignore[arg-type]
        )
    assert attempts == 2
    assert target_app.state.bot is None
    assert target_app.state.telegram_ready is False


@pytest.mark.asyncio
async def test_wait_for_db_ready_handles_ready_and_early_exit() -> None:
    ready = asyncio.Event()
    ready.set()
    never = asyncio.create_task(asyncio.sleep(10))
    try:
        assert await bot_module.wait_for_db_ready(never, ready) is True
    finally:
        never.cancel()
        await asyncio.gather(never, return_exceptions=True)

    # Server exits before DB ready event fires -> returns False promptly
    unready = asyncio.Event()

    async def exit_early() -> None:
        await asyncio.sleep(0.01)

    exiting = asyncio.create_task(exit_early())
    assert await bot_module.wait_for_db_ready(exiting, unready) is False


@pytest.mark.asyncio
async def test_start_bot_if_configured_dev_mode_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "dev_mode", True)
    monkeypatch.setattr(settings, "bot_token", "987654321:ValidLookingToken")
    bot, dp, task, failed = await bot_module._start_bot_if_configured(asyncio.Event())
    assert (bot, dp, task, failed) == (None, None, None, False)

    monkeypatch.setattr(settings, "dev_mode", False)
    monkeypatch.setattr(
        bot_module,
        "start_telegram_polling_with_retry",
        AsyncMock(side_effect=RuntimeError("telegram unreachable")),
    )
    bot, dp, task, failed = await bot_module._start_bot_if_configured(asyncio.Event())
    assert (bot, dp, task, failed) == (None, None, None, True)
    assert bot_module.app.state.telegram_ready is False


@pytest.mark.asyncio
async def test_await_core_tasks_detects_task_exception() -> None:
    async def boom() -> None:
        raise ValueError("fatal loop crash")

    failing_task = asyncio.create_task(boom())
    has_err = await bot_module._await_core_tasks([failing_task])
    assert has_err is True

    async def ok() -> None:
        await asyncio.sleep(0.01)

    ok_task = asyncio.create_task(ok())
    assert await bot_module._await_core_tasks([ok_task]) is False


@pytest.mark.asyncio
async def test_shutdown_services_stops_tasks_closes_session_and_releases_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_close_db = AsyncMock()
    released = False

    def fake_release() -> None:
        nonlocal released
        released = True

    monkeypatch.setattr(bot_module, "close_db", fake_close_db)
    monkeypatch.setattr(bot_module.lock, "release", fake_release)
    monkeypatch.setattr(settings, "dev_mode", False)

    stop_event = asyncio.Event()
    server = SimpleNamespace(should_exit=False)
    server_task = asyncio.create_task(asyncio.sleep(10))
    worker_task = asyncio.create_task(asyncio.sleep(10))
    fake_bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))

    await bot_module._shutdown_services(
        server,  # type: ignore[arg-type]
        server_task,
        [server_task, worker_task],
        fake_bot,  # type: ignore[arg-type]
        stop_event,
    )
    assert stop_event.is_set() is True
    assert server.should_exit is True
    assert bot_module.app.state.telegram_ready is False
    fake_bot.session.close.assert_awaited_once()
    fake_close_db.assert_awaited_once()
    assert released is True


@pytest.mark.asyncio
async def test_bot_startup_helpers_and_session_restore_guards(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # setup_bot_commands logs warning and exits cleanly if default scope fails
    broken_bot = SimpleNamespace(set_my_commands=AsyncMock(side_effect=RuntimeError("offline")))
    await bot_module.setup_bot_commands(broken_bot)  # type: ignore[arg-type]

    # _start_uvicorn_server initializes readiness and returns server + task
    monkeypatch.setattr(settings, "dev_mode", True)
    fake_serve = AsyncMock()
    monkeypatch.setattr(bot_module.uvicorn.Server, "serve", fake_serve)
    server, task = bot_module._start_uvicorn_server()
    await task
    assert server is not None
    assert bot_module.app.state.telegram_ready is None
    fake_serve.assert_awaited_once()

    # _wrap_bot_session ignores missing/non-callable/already-wrapped sessions
    state: dict[str, object] = {"failures": 0, "shutting_down": False, "wrapped_sessions": []}
    target_app = SimpleNamespace(state=SimpleNamespace(telegram_ready=True))
    bot_module._wrap_bot_session(SimpleNamespace(session=None), state, target_app, 3)
    bad_session = SimpleNamespace(make_request=None)
    bot_module._wrap_bot_session(SimpleNamespace(session=bad_session), state, target_app, 3)
    assert state["wrapped_sessions"] == []

    # _restore_wrapped_sessions handles read-only session objects cleanly
    class FrozenSession:
        @property
        def make_request(self) -> None:
            return None

        @make_request.setter
        def make_request(self, _val: object) -> None:
            raise AttributeError("immutable")

    wrapped = [(FrozenSession(), lambda *_a: None)]
    bot_module._restore_wrapped_sessions(wrapped)
    assert wrapped == []

    # start_telegram_polling_with_retry aborts cleanly when stop_event fires during retry backoff
    stop_event = asyncio.Event()
    calls = 0

    def fail_then_stop(_token: str) -> object:
        nonlocal calls
        calls += 1
        stop_event.set()
        return SimpleNamespace(
            get_me=AsyncMock(side_effect=RuntimeError("temporary outage")),
            session=SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("close fail"))),
        )

    with caplog.at_level(logging.WARNING, logger="nail_studio.main"):
        res = await bot_module.start_telegram_polling_with_retry(
            target_app,
            "123:real_token",
            stop_event=stop_event,
            max_attempts=3,
            base_retry_delay=5.0,
            bot_factory=fail_then_stop,  # type: ignore[arg-type]
        )
    assert res == (None, None, None)
    assert calls == 1
    assert any("close fail" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_main_handles_lock_conflict_early_server_exit_and_clean_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bot_module, "init_config", lambda: None)

    # 1. Another instance holds the lock -> exit 0
    monkeypatch.setattr(bot_module.lock, "acquire", lambda: False)
    with pytest.raises(SystemExit) as lock_exit:
        await bot_module.main()
    assert lock_exit.value.code == 0

    # 2. Server exits before DB ready -> release lock and exit 1
    released = False

    def _release() -> None:
        nonlocal released
        released = True

    monkeypatch.setattr(bot_module.lock, "acquire", lambda: True)
    monkeypatch.setattr(bot_module.lock, "release", _release)
    monkeypatch.setattr(bot_module, "_start_uvicorn_server", lambda: (SimpleNamespace(should_exit=False), asyncio.create_task(asyncio.sleep(0))))
    monkeypatch.setattr(bot_module, "wait_for_db_ready", AsyncMock(return_value=False))
    with pytest.raises(SystemExit) as db_exit:
        await bot_module.main()
    assert db_exit.value.code == 1
    assert released is True

    # 3. Clean run stops cleanly on shutdown event
    monkeypatch.setattr(bot_module, "wait_for_db_ready", AsyncMock(return_value=True))
    monkeypatch.setattr(bot_module, "_register_shutdown_signals", lambda _loop, on_sig: on_sig())
    monkeypatch.setattr(bot_module, "_start_bot_if_configured", AsyncMock(return_value=(None, None, None, False)))
    monkeypatch.setattr(bot_module, "is_local_preview_enabled", lambda: True)
    monkeypatch.setattr(bot_module, "booking_watchdog_loop", AsyncMock(return_value=None))
    shutdown_mock = AsyncMock()
    monkeypatch.setattr(bot_module, "_shutdown_services", shutdown_mock)
    monkeypatch.setattr(bot_module, "_start_uvicorn_server", lambda: (SimpleNamespace(should_exit=False), asyncio.create_task(asyncio.sleep(0))))
    await bot_module.main()
    shutdown_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_polling_cleans_up_candidate_session_on_cancelled_error() -> None:
    close_mock = AsyncMock()
    started = asyncio.Event()

    def _cancelling_bot_factory(_token: str):
        async def _slow_get_me():
            started.set()
            await asyncio.sleep(10)

        return SimpleNamespace(
            get_me=_slow_get_me,
            session=SimpleNamespace(close=close_mock),
        )

    fake_app = SimpleNamespace(state=SimpleNamespace(bot=None, telegram_ready=False))
    task = asyncio.create_task(
        bot_module.start_telegram_polling_with_retry(
            fake_app,
            "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
            bot_factory=_cancelling_bot_factory,
            dispatcher_factory=lambda: SimpleNamespace(include_router=lambda _r: None),
            commands_setup=AsyncMock(),
            routers=(),
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    close_mock.assert_awaited_once()
    assert fake_app.state.bot is None
    assert fake_app.state.telegram_ready is False


@pytest.mark.asyncio
async def test_main_registers_shutdown_signals_before_wait_for_db_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    monkeypatch.setattr(bot_module, "init_config", lambda: None)
    monkeypatch.setattr(bot_module.lock, "acquire", lambda: True)
    monkeypatch.setattr(bot_module.lock, "release", lambda: None)
    monkeypatch.setattr(
        bot_module,
        "_start_uvicorn_server",
        lambda: (SimpleNamespace(should_exit=False), asyncio.create_task(asyncio.sleep(0))),
    )
    monkeypatch.setattr(
        bot_module,
        "_register_shutdown_signals",
        lambda _loop, on_sig: (order.append("signals"), on_sig()),
    )

    async def _wait_db(_srv, _ev):
        order.append("wait_db")
        return True

    monkeypatch.setattr(bot_module, "wait_for_db_ready", _wait_db)
    monkeypatch.setattr(bot_module, "_start_bot_if_configured", AsyncMock(return_value=(None, None, None, False)))
    monkeypatch.setattr(bot_module, "is_local_preview_enabled", lambda: True)
    monkeypatch.setattr(bot_module, "booking_watchdog_loop", AsyncMock(return_value=None))
    monkeypatch.setattr(bot_module, "_shutdown_services", AsyncMock())
    await bot_module.main()
    assert order == ["signals", "wait_db"]

