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
    test_app = FastAPI()
    # Import exception handlers from main app
    for exc_class, handler in app.exception_handlers.items():
        test_app.add_exception_handler(exc_class, handler)

    @test_app.get("/test-permission-error")
    async def route_permission():
        raise PermissionError("Доступ запрещен")

    @test_app.get("/test-lookup-error")
    async def route_lookup():
        raise LookupError("Мастер не найден")

    @test_app.get("/test-entity-not-found")
    async def route_not_found():
        raise EntityNotFoundError("Missing catalog entry")

    @test_app.get("/test-value-error-bad-request")
    async def route_bad_request():
        raise ValueError("Некорректный формат времени")

    transport = ASGITransport(app=test_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        r_perm = await client.get("/test-permission-error")
        assert r_perm.status_code == 403
        assert r_perm.json()["detail"] == "Доступ запрещен"

        r_lookup = await client.get("/test-lookup-error")
        assert r_lookup.status_code == 404
        assert r_lookup.json()["detail"] == "Мастер не найден"

        r_not_found = await client.get("/test-entity-not-found")
        assert r_not_found.status_code == 404

        r_bad = await client.get("/test-value-error-bad-request")
        assert r_bad.status_code == 400
        assert r_bad.json()["detail"] == "Некорректный формат времени"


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
