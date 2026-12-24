from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from core.config import settings
from core.master_binding_service import (
    bind_master_by_invite_token,
    create_master_bind_invite,
)
from core.models import Master, User, utc_now_naive


def _fake_message(*, user_id: int, username: str | None, text: str, bot=None):
    return SimpleNamespace(
        from_user=SimpleNamespace(id=user_id, username=username),
        text=text,
        bot=bot,
        chat=SimpleNamespace(type="private", id=user_id),
        answer=AsyncMock(),
    )


def _fake_callback(*, user_id: int, data: str, bot=None, text: str = "card"):
    return SimpleNamespace(
        from_user=SimpleNamespace(id=user_id, username="admin_user"),
        data=data,
        bot=bot,
        message=SimpleNamespace(
            chat=SimpleNamespace(type="private", id=user_id),
            text=text,
            edit_text=AsyncMock(),
        ),
        answer=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_master_invite_link_is_hashed_single_use_and_expires(
    client: AsyncClient,
    db_session,
    monkeypatch,
):
    from api.app import app
    from api.dependencies import get_bot
    from handlers import client as client_handler

    @asynccontextmanager
    async def _session_ctx():
        yield db_session

    admin_hdr = {"X-Dev-User-Id": "5568814893"}
    monkeypatch.setattr(client_handler, "get_session", _session_ctx)

    fake_bot = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="nail_studio_bot")))
    prev_override = app.dependency_overrides.get(get_bot)
    app.dependency_overrides[get_bot] = lambda: fake_bot
    try:
        res = await client.post("/api/admin/masters/1/invite", headers=admin_hdr)
    finally:
        if prev_override is not None:
            app.dependency_overrides[get_bot] = prev_override
        else:
            app.dependency_overrides.pop(get_bot, None)

    assert res.status_code == 200
    body = res.json()
    raw_token = body["token"]
    assert body["master_id"] == 1
    assert body["deep_link"] == f"https://t.me/nail_studio_bot?start=bind_{raw_token}"

    master = await db_session.get(Master, 1)
    assert master is not None
    assert master.bind_token_hash is not None
    assert raw_token not in master.bind_token_hash

    # Channel 1 redemption via /start bind_<token>
    msg = _fake_message(user_id=701001, username="master_one", text=f"/start bind_{raw_token}")
    await client_handler.handle_start(msg)
    msg.answer.assert_awaited_once()
    assert "КАБИНЕТ МАСТЕРА" in msg.answer.call_args[0][0]

    await db_session.refresh(master)
    assert master.telegram_id == 701001
    assert master.bind_token_hash is None
    assert master.bind_token_expires_at is None
    u = (await db_session.execute(select(User).where(User.telegram_id == 701001))).scalar_one()
    assert u.role == "master"

    # Reusing the same token must fail
    msg_reuse = _fake_message(user_id=701002, username="attacker", text=f"/start bind_{raw_token}")
    await client_handler.handle_start(msg_reuse)
    assert "недействительна или уже использована" in msg_reuse.answer.call_args[0][0]
    u_attacker = (await db_session.execute(select(User).where(User.telegram_id == 701002))).scalar_one_or_none()
    assert u_attacker is None

    # Expired invite token fails and clears hash
    invite_exp = await create_master_bind_invite(db_session, 2)
    m2 = await db_session.get(Master, 2)
    assert m2 is not None
    m2.bind_token_expires_at = utc_now_naive() - timedelta(minutes=1)
    await db_session.commit()
    with pytest.raises(ValueError, match="истёк"):
        await bind_master_by_invite_token(db_session, 702002, invite_exp.token)
    await db_session.refresh(m2)
    assert m2.telegram_id is None
    assert m2.bind_token_hash is None


@pytest.mark.asyncio
async def test_admin_direct_numeric_telegram_id_binding_and_conflict(client: AsyncClient, db_session):
    admin_hdr = {"X-Dev-User-Id": "5568814893"}

    create_res = await client.post(
        "/api/admin/masters",
        json={
            "full_name": "Екатерина Прямая",
            "specialization": "Маникюр",
            "experience_years": 4,
            "telegram_id": 88001122,
        },
        headers=admin_hdr,
    )
    assert create_res.status_code == 200
    created_id = create_res.json()["id"]
    assert create_res.json()["telegram_id"] == 88001122

    # Duplicate telegram_id on another master returns 409 Conflict
    dup_res = await client.put(
        "/api/admin/masters/1",
        json={"telegram_id": 88001122},
        headers=admin_hdr,
    )
    assert dup_res.status_code == 409

    # Explicit clearing works cleanly
    clear_res = await client.put(
        f"/api/admin/masters/{created_id}",
        json={"telegram_id": None},
        headers=admin_hdr,
    )
    assert clear_res.status_code == 200
    assert clear_res.json()["telegram_id"] is None

    # Now Master #1 can claim that telegram_id
    rebind_res = await client.put(
        "/api/admin/masters/1",
        json={"telegram_id": 88001122},
        headers=admin_hdr,
    )
    assert rebind_res.status_code == 200
    assert rebind_res.json()["telegram_id"] == 88001122


@pytest.mark.asyncio
async def test_username_start_triggers_2step_admin_approval_and_never_auto_binds(
    db_session,
    monkeypatch,
):
    from handlers import admin as admin_handler
    from handlers import client as client_handler

    @asynccontextmanager
    async def _session_ctx():
        yield db_session

    monkeypatch.setattr(client_handler, "get_session", _session_ctx)
    monkeypatch.setattr(admin_handler, "get_session", _session_ctx)
    monkeypatch.setattr(settings, "admin_telegram_ids", [5568814893])

    m1 = await db_session.get(Master, 1)
    m2 = await db_session.get(Master, 2)
    assert m1 is not None and m2 is not None
    m1.telegram_username = "@anna_verify"
    m2.telegram_username = "@kristina_verify"
    await db_session.commit()

    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=91)))

    # /start without invite token -> NO silent auto-bind; admin receives confirmation buttons
    msg1 = _fake_message(user_id=770011, username="anna_verify", text="/start", bot=bot)
    await client_handler.handle_start(msg1)

    await db_session.refresh(m1)
    assert m1.telegram_id is None
    assert "подтверждения" in msg1.answer.call_args[0][0].lower()
    bot.send_message.assert_awaited_once()
    sent_markup = bot.send_message.call_args.kwargs["reply_markup"]
    callbacks = [btn.callback_data for row in sent_markup.inline_keyboard for btn in row]
    assert callbacks == [f"admin_mbind:{m1.id}:770011:approve", f"admin_mbind:{m1.id}:770011:decline"]

    # Admin clicks decline -> stays unbound
    decline_call = _fake_callback(user_id=5568814893, data=f"admin_mbind:{m1.id}:770011:decline", bot=bot)
    await admin_handler.cb_admin_master_bind_decision(decline_call)
    await db_session.refresh(m1)
    assert m1.telegram_id is None

    # Admin clicks approve -> binds m1 + promotes role to master + notifies master
    approve_call = _fake_callback(user_id=5568814893, data=f"admin_mbind:{m1.id}:770011:approve", bot=bot)
    await admin_handler.cb_admin_master_bind_decision(approve_call)
    await db_session.refresh(m1)
    assert m1.telegram_id == 770011
    u_master = (await db_session.execute(select(User).where(User.telegram_id == 770011))).scalar_one()
    assert u_master.role == "master"
    assert bot.send_message.await_count == 2


def test_alembic_master_bind_token_migration_upgrade_and_downgrade(tmp_path: Path):
    import sqlite3

    from alembic.config import Config

    from alembic import command

    db_file = tmp_path / "bind_mig.db"
    alembic_cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    alembic_cfg.attributes["database_url"] = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    command.upgrade(alembic_cfg, "head")
    conn = sqlite3.connect(str(db_file))
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(masters)").fetchall()}
        assert {"bind_token_hash", "bind_token_expires_at"} <= cols
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(masters)").fetchall()}
        assert "ix_masters_bind_token_hash" in indexes
    finally:
        conn.close()

    command.downgrade(alembic_cfg, "f2c8d1e9a401")
    conn = sqlite3.connect(str(db_file))
    try:
        cols_after = {row[1] for row in conn.execute("PRAGMA table_info(masters)").fetchall()}
        assert "bind_token_hash" not in cols_after
        assert "bind_token_expires_at" not in cols_after
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_create_master_preserves_master_on_concurrent_user_insert(tmp_path: Path, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from core.catalog_service import create_master
    from core.db_transactions import configure_sqlite_engine
    from core.models import Base

    db_file = tmp_path / "create_master_race.db"
    eng = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    configure_sqlite_engine(eng.sync_engine)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

    try:
        async with sm() as seed:
            seed.add(User(telegram_id=5568814893, full_name="Admin", role="admin", is_active=True))
            # Pre-seed peer user so the savepoint flush hits a real committed UNIQUE constraint
            seed.add(User(telegram_id=888999001, full_name="Peer", role="client", is_active=True))
            await seed.commit()

        raced = {"hidden_once": False}

        async with sm() as s:
            orig_execute = s.execute

            async def _hide_peer_user_once(stmt, *args, **kwargs):
                res = await orig_execute(stmt, *args, **kwargs)
                if not raced["hidden_once"] and "FROM users" in str(stmt) and "telegram_id" in str(stmt):
                    raced["hidden_once"] = True
                    from unittest.mock import MagicMock

                    fake = MagicMock()
                    fake.scalar_one_or_none.return_value = None
                    return fake
                return res

            monkeypatch.setattr(s, "execute", _hide_peer_user_once)
            created = await create_master(
                s,
                full_name="Гонка Мастер",
                specialization="Маникюр",
                telegram_id=888999001,
                admin_telegram_id=5568814893,
            )
            assert created.telegram_id == 888999001
            assert raced["hidden_once"] is True

        async with sm() as check:
            masters = list((await check.execute(select(Master))).scalars())
            assert len(masters) == 1
            assert masters[0].full_name == "Гонка Мастер"
            assert masters[0].telegram_id == 888999001
            u = (await check.execute(select(User).where(User.telegram_id == 888999001))).scalar_one()
            assert u.role == "master"
    finally:
        await eng.dispose()

