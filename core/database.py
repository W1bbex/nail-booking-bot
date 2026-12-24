from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from core.config import settings
from core.db_transactions import configure_sqlite_engine
from core.logger import setup_logger
from core.models import Master, Service, to_money

PROJECT_ROOT = Path(__file__).resolve().parent.parent

logger = setup_logger("database")

engine = create_async_engine(settings.database_url, echo=False, hide_parameters=True)
async_session_maker = async_sessionmaker(engine, expire_on_commit=False)
configure_sqlite_engine(engine.sync_engine)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_maker() as session:
        yield session


@asynccontextmanager
async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_maker() as session:
        yield session


def _run_alembic_upgrade(database_url: str | None = None) -> None:
    from alembic.config import Config

    from alembic import command

    alembic_cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    if database_url:
        alembic_cfg.attributes["database_url"] = database_url
    command.upgrade(alembic_cfg, "head")


async def init_db() -> None:
    import core.config as core_config
    from core.backup import backup_sqlite_database

    if settings.db_path.is_file() and settings.db_path.stat().st_size > 0:
        backup_dir = (
            core_config.DATA_DIR / "preview_backups"
            if core_config.is_local_preview_enabled()
            else None
        )
        backup_file = await asyncio.to_thread(
            backup_sqlite_database,
            db_path=settings.db_path,
            backup_dir=backup_dir,
        )
        if backup_file is None:
            logger.warning("Pre-migration safety backup skipped or failed; proceeding with Alembic upgrade.")

    logger.info("Applying database migrations via Alembic...")
    await asyncio.to_thread(_run_alembic_upgrade, settings.database_url)

    # Seed initial data if tables are empty
    async with async_session_maker() as session:
        # Check masters
        res_m = await session.execute(select(Master).limit(1))
        if not res_m.scalar_one_or_none():
            logger.info("Seeding initial masters...")
            for m_data in settings.initial_masters:
                raw_tg_username = m_data.get("telegram_username")
                tg_username = (
                    raw_tg_username.strip().lstrip("@")
                    if isinstance(raw_tg_username, str) and raw_tg_username.strip()
                    else None
                )
                raw_tg_id = m_data.get("telegram_id")
                tg_id = raw_tg_id if isinstance(raw_tg_id, int) and not isinstance(raw_tg_id, bool) else None
                master = Master(
                    id=m_data.get("id"),
                    full_name=m_data["full_name"],
                    specialization=m_data.get("specialization", ""),
                    experience_years=(
                        m_data["experience_years"]
                        if m_data.get("experience_years") is not None
                        else 3
                    ),
                    is_active=m_data.get("is_active", True),
                    telegram_username=tg_username,
                    telegram_id=tg_id,
                )
                session.add(master)
            await session.commit()

        # Check services
        res_s = await session.execute(select(Service).limit(1))
        if not res_s.scalar_one_or_none():
            logger.info("Seeding initial nail services...")
            for s_data in settings.initial_services:
                service = Service(
                    id=s_data.get("id"),
                    category=s_data.get("category", "Маникюр"),
                    name=s_data["name"],
                    description=s_data.get("description"),
                    duration_minutes=s_data.get("duration_minutes", 60),
                    price=to_money(s_data.get("price", 0)),
                    is_active=s_data.get("is_active", True),
                )
                session.add(service)
            await session.commit()

    logger.info("Database initialized successfully.")


async def close_db() -> None:
    """Checkpoint SQLite WAL and dispose the async engine cleanly on shutdown."""
    try:
        async with engine.begin() as conn:
            if conn.dialect.name == "sqlite":
                await conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
    except Exception as exc:
        logger.warning(f"SQLite WAL checkpoint on shutdown skipped: {exc}")
    finally:
        await engine.dispose()
