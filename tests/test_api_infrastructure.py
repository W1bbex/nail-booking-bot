from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from api.app import app
from api.dependencies import get_bot
from core.exceptions import EntityNotFoundError


def test_get_bot_from_app_state():
    mock_request = MagicMock()
    mock_bot = MagicMock()
    mock_request.app.state.bot = mock_bot

    result = get_bot(mock_request)
    assert result is mock_bot


def test_get_bot_returns_none_when_app_state_empty():
    mock_request = MagicMock()
    del mock_request.app.state.bot

    result = get_bot(mock_request)
    assert result is None


@pytest.mark.asyncio
async def test_global_exception_handlers():
    from core.exceptions import DomainError, DomainPermissionError

    test_app = FastAPI()
    for exc_class, handler in app.exception_handlers.items():
        test_app.add_exception_handler(exc_class, handler)

    @test_app.get("/test-permission-error")
    async def route_permission():
        raise DomainPermissionError("Доступ запрещен")

    @test_app.get("/test-entity-not-found")
    async def route_not_found():
        raise EntityNotFoundError("Missing catalog entry")

    @test_app.get("/test-domain-error")
    async def route_domain_error():
        raise DomainError("Некорректный формат времени")

    @test_app.get("/test-raw-permission-error")
    async def route_raw_permission():
        raise PermissionError("/etc/secret: denied")

    @test_app.get("/test-raw-lookup-error")
    async def route_raw_lookup():
        raise LookupError("internal_key")

    @test_app.get("/test-raw-value-error")
    async def route_raw_value():
        raise ValueError("raw internal parse error")

    transport = ASGITransport(app=test_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        r_perm = await client.get("/test-permission-error")
        assert r_perm.status_code == 403
        assert r_perm.json()["detail"] == "Доступ запрещен"

        r_not_found = await client.get("/test-entity-not-found")
        assert r_not_found.status_code == 404

        r_bad = await client.get("/test-domain-error")
        assert r_bad.status_code == 400
        assert r_bad.json()["detail"] == "Некорректный формат времени"

        assert (await client.get("/test-raw-permission-error")).status_code == 500
        assert (await client.get("/test-raw-lookup-error")).status_code == 500
        assert (await client.get("/test-raw-value-error")).status_code == 500


def test_alembic_config_resolves():
    from pathlib import Path

    from alembic.config import Config

    alembic_ini = Path(__file__).resolve().parents[1] / "alembic.ini"
    alembic_cfg = Config(str(alembic_ini))
    url = alembic_cfg.get_main_option("sqlalchemy.url")
    assert url is not None


@pytest.mark.asyncio
async def test_wait_for_db_ready_blocks_until_event_or_detects_server_exit():
    import asyncio

    from bot import wait_for_db_ready

    ready_event = asyncio.Event()

    async def healthy_server():
        await asyncio.sleep(0.1)

    server_task = asyncio.create_task(healthy_server())
    wait_task = asyncio.create_task(wait_for_db_ready(server_task, ready_event))
    await asyncio.sleep(0.01)
    assert not wait_task.done()

    ready_event.set()
    assert await wait_task is True
    await server_task

    async def crashing_server():
        await asyncio.sleep(0.01)

    never_ready = asyncio.Event()
    crashed_task = asyncio.create_task(crashing_server())
    assert await wait_for_db_ready(crashed_task, never_ready) is False


@pytest.mark.asyncio
async def test_attach_telegram_readiness_hooks_tracks_startup_shutdown_and_task_exit():
    import asyncio
    from types import SimpleNamespace

    from aiogram import Dispatcher

    from bot import attach_telegram_readiness_hooks

    dp = Dispatcher()
    fake_app = SimpleNamespace(state=SimpleNamespace(telegram_ready=False))
    on_done = attach_telegram_readiness_hooks(dp, fake_app)

    assert fake_app.state.telegram_ready is False
    await dp.emit_startup()
    assert fake_app.state.telegram_ready is True

    await dp.emit_shutdown()
    assert fake_app.state.telegram_ready is False

    await dp.emit_startup()
    assert fake_app.state.telegram_ready is True

    async def dummy_polling():
        return None

    t = asyncio.create_task(dummy_polling())
    t.add_done_callback(on_done)
    await t
    await asyncio.sleep(0)
    assert fake_app.state.telegram_ready is False


@pytest.mark.asyncio
async def test_attach_telegram_readiness_tracks_polling_connection_errors_and_recovery():
    import asyncio
    from types import SimpleNamespace

    from aiogram import Bot, Dispatcher
    from aiogram.client.session.base import BaseSession
    from aiogram.methods import GetMe, GetUpdates
    from aiogram.types import Update
    from aiogram.types import User as TgUser

    from bot import attach_telegram_readiness_hooks

    dp = Dispatcher()
    fake_app = SimpleNamespace(state=SimpleNamespace(telegram_ready=False))
    on_done = attach_telegram_readiness_hooks(dp, fake_app, failure_threshold=3)

    call_count = 0
    recovered_event = asyncio.Event()

    class StubPollingSession(BaseSession):
        async def close(self) -> None:
            return None

        async def make_request(self, bot, method, timeout=None):
            nonlocal call_count
            if isinstance(method, GetMe):
                return TgUser(id=123456, is_bot=True, first_name="TestBot", username="test_bot")
            if isinstance(method, GetUpdates):
                call_count += 1
                if call_count <= 3:
                    raise ConnectionError(f"Simulated network drop #{call_count}")
                recovered_event.set()
                await asyncio.sleep(0.01)
                return list[Update]()
            raise AssertionError(f"Unexpected method: {method}")

        async def stream_content(self, url, headers=None, timeout=0, chunk_size=65536, raise_for_status=True):
            if False:
                yield b""

    bot = Bot(token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=StubPollingSession())
    polling_task = asyncio.create_task(
        dp.start_polling(
            bot,
            allowed_updates=["message", "callback_query"],
            handle_signals=False,
            close_bot_session=True,
            backoff_config=__import__("aiogram.utils.backoff", fromlist=["BackoffConfig"]).BackoffConfig(
                min_delay=0.01, max_delay=0.02, factor=1.1, jitter=0.0
            ),
        )
    )
    polling_task.add_done_callback(on_done)
    try:
        # Wait until 3rd error flips readiness False, then recovery flips it True
        for _ in range(100):
            if call_count >= 3 and fake_app.state.telegram_ready is False:
                break
            await asyncio.sleep(0.01)
        assert fake_app.state.telegram_ready is False

        await asyncio.wait_for(recovered_event.wait(), timeout=2.0)
        await asyncio.sleep(0.02)
        assert fake_app.state.telegram_ready is True
    finally:
        await dp.stop_polling()
        await asyncio.wait_for(polling_task, timeout=2.0)
    assert fake_app.state.telegram_ready is False


@pytest.mark.asyncio
async def test_start_telegram_polling_with_retry_recovers_and_raises_when_exhausted():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from aiogram import Dispatcher

    from bot import start_telegram_polling_with_retry

    # Case 1: Transient get_me failure recovers on 2nd attempt
    attempts = 0

    def _flaky_bot_factory(_token: str):
        nonlocal attempts
        attempts += 1
        cur = attempts

        async def _get_me():
            if cur == 1:
                raise ConnectionError("Temporary Telegram outage")
            return SimpleNamespace(id=100, username="ok_bot")

        return SimpleNamespace(
            get_me=_get_me,
            session=SimpleNamespace(close=AsyncMock()),
        )

    fake_app = SimpleNamespace(state=SimpleNamespace(bot=None, telegram_ready=False))
    created_dps = []

    def _dp_factory():
        dp = Dispatcher()
        dp.start_polling = AsyncMock(return_value=None)
        created_dps.append(dp)
        return dp

    bot_obj, dp_obj, bot_task = await start_telegram_polling_with_retry(
        fake_app,
        "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
        max_attempts=3,
        base_retry_delay=0.01,
        bot_factory=_flaky_bot_factory,
        dispatcher_factory=_dp_factory,
        commands_setup=AsyncMock(),
        routers=(),
    )
    assert attempts == 2
    assert bot_obj is not None and fake_app.state.bot is bot_obj
    assert dp_obj is not None and bot_task is not None
    await bot_task

    # Case 2: All attempts fail -> raises RuntimeError for clean non-zero exit
    def _failing_bot_factory(_token: str):
        return SimpleNamespace(
            get_me=AsyncMock(side_effect=ConnectionError("Persistent outage")),
            session=SimpleNamespace(close=AsyncMock()),
        )

    fake_app2 = SimpleNamespace(state=SimpleNamespace(bot=None, telegram_ready=False))
    with pytest.raises(RuntimeError, match="after 2 attempts"):
        await start_telegram_polling_with_retry(
            fake_app2,
            "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
            max_attempts=2,
            base_retry_delay=0.01,
            bot_factory=_failing_bot_factory,
            dispatcher_factory=_dp_factory,
            commands_setup=AsyncMock(),
            routers=(),
        )
    assert fake_app2.state.bot is None
    assert fake_app2.state.telegram_ready is False


@pytest.mark.asyncio
async def test_api_does_not_leak_stdlib_permission_or_lookup_errors(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api import routes_admin_salon

    def _os_perm_error(_payload):
        raise PermissionError("/etc/secret/config.json: Permission denied")

    monkeypatch.setattr(routes_admin_salon, "update_salon_settings", _os_perm_error)
    res_perm = await client.put(
        "/api/admin/salon",
        json={"phone": "+79991112233"},
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_perm.status_code == 500
    assert "/etc/secret" not in res_perm.text

    def _internal_key_error(_payload):
        raise KeyError("internal_secret_key")

    monkeypatch.setattr(routes_admin_salon, "update_salon_settings", _internal_key_error)
    res_key = await client.put(
        "/api/admin/salon",
        json={"phone": "+79991112233"},
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_key.status_code == 500
    assert "internal_secret_key" not in res_key.text

