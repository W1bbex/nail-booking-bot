import atexit
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import AsyncGenerator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

_TEST_RUNTIME_DIR = Path(tempfile.mkdtemp(prefix="nail_bot_test_"))


def _cleanup_test_runtime_dir() -> None:
    logging.shutdown()
    shutil.rmtree(_TEST_RUNTIME_DIR, ignore_errors=True)


atexit.register(_cleanup_test_runtime_dir)

(_TEST_RUNTIME_DIR / "config.json").write_text(
    json.dumps(
        {
            "salon": {
                "name": "Nail Atelier",
                "tagline": "Студия маникюра и ухода",
                "address": "Тестовый адрес",
                "phone": "+7 (999) 000-00-00",
                "working_hours": "Ежедневно с 10:00 до 21:00",
                "timezone": "Europe/Moscow",
            },
            "server": {"host": "127.0.0.1", "port": 8080},
            "booking": {
                "slot_step_minutes": 30,
                "work_start_hour": 10,
                "work_end_hour": 21,
                "horizon_days": 14,
                "allow_client_cancel_hours": 2,
                "min_lead_minutes": 30,
            },
            "admin_telegram_ids": [],
            "initial_masters": [
                {
                    "id": 1,
                    "full_name": "Мастер 1",
                    "specialization": "Топ-мастер",
                    "experience_years": 5,
                    "is_active": True,
                },
                {
                    "id": 2,
                    "full_name": "Мастер 2",
                    "specialization": "Мастер",
                    "experience_years": 3,
                    "is_active": True,
                },
            ],
            "initial_services": [
                {
                    "id": 1,
                    "category": "Маникюр",
                    "name": "Комплекс",
                    "duration_minutes": 90,
                    "price": 2400,
                    "is_active": True,
                }
            ],
        },
        ensure_ascii=False,
    ),
    encoding="utf-8",
)
(_TEST_RUNTIME_DIR / ".env").write_text("BOT_TOKEN=123456789:AAFakeTestToken\n", encoding="utf-8")
for _polluted_var in (
    "NAIL_LOCAL_PREVIEW",
    "NAIL_CONFIG_PATH",
    "NAIL_SERVER_HOST",
    "NAIL_SERVER_PORT",
    "NAIL_DEV_MODE",
    "BOT_TOKEN",
):
    os.environ.pop(_polluted_var, None)
os.environ["NAIL_BASE_DIR"] = str(_TEST_RUNTIME_DIR)

import core.config as core_config  # noqa: E402
from api.app import app  # noqa: E402
from core.config import settings  # noqa: E402
from core.database import get_db  # noqa: E402
from core.db_transactions import configure_sqlite_engine  # noqa: E402
from core.models import Base, Master, Service, User  # noqa: E402

# In-memory test SQLite DB
TEST_DB_URL = "sqlite+aiosqlite:///:memory:"

test_engine = create_async_engine(
    TEST_DB_URL,
    echo=False,
    poolclass=StaticPool,
    connect_args={"check_same_thread": False},
)
TestingSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)
configure_sqlite_engine(
    test_engine.sync_engine,
    enable_wal=False,
    busy_timeout_ms=0,
    enable_immediate=False,
)


@pytest.fixture(autouse=True)
def setup_test_settings():
    old_cfg_path = core_config.CONFIG_PATH
    old_db_path = core_config.DB_PATH
    old_dev = settings.dev_mode
    old_host = settings.host
    old_port = settings.port
    old_pub = settings.public_url
    old_admins = list(settings.admin_telegram_ids)
    old_salon = dict(settings.salon)
    old_booking = dict(settings.booking)
    old_token = settings.bot_token
    old_db_url = settings.database_url
    old_masters = list(settings.initial_masters)
    old_services = list(settings.initial_services)
    old_origins = list(settings.allowed_origins)
    settings.dev_mode = True
    for test_admin_id in (5568814893, 999000199):
        if test_admin_id not in settings.admin_telegram_ids:
            settings.admin_telegram_ids.append(test_admin_id)
    yield
    core_config.CONFIG_PATH = old_cfg_path
    core_config.DB_PATH = old_db_path
    settings.dev_mode = old_dev
    settings.host = old_host
    settings.port = old_port
    settings.public_url = old_pub
    settings.admin_telegram_ids = old_admins
    settings.salon = old_salon
    settings.booking = old_booking
    settings.bot_token = old_token
    settings.database_url = old_db_url
    settings.initial_masters = old_masters
    settings.initial_services = old_services
    settings.allowed_origins = old_origins


@pytest_asyncio.fixture(scope="function")
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with TestingSessionLocal() as session:
        # Seed test master
        m1 = Master(
            id=1,
            full_name="Анна Смирнова",
            specialization="Топ-мастер",
            experience_years=5,
            is_active=True,
        )
        m2 = Master(
            id=2,
            full_name="Кристина Романова",
            specialization="Мастер сервиса",
            experience_years=3,
            is_active=True,
        )
        session.add_all([m1, m2])

        # Seed test services
        s1 = Service(
            id=1,
            category="Комплексы",
            name="Комплекс Маникюр + Гель-лак",
            duration_minutes=90,
            price=2400.0,
            is_active=True,
        )
        s2 = Service(
            id=2,
            category="Маникюр",
            name="Экспресс-маникюр",
            duration_minutes=30,
            price=1200.0,
            is_active=True,
        )
        s3 = Service(
            id=3,
            category="Маникюр",
            name="Классический маникюр",
            duration_minutes=60,
            price=1600.0,
            is_active=True,
        )
        session.add_all([s1, s2, s3])

        # Seed test users
        u_client = User(
            id=1,
            telegram_id=999000101,
            full_name="Тестовая Дарья",
            phone="+79991112233",
            role="client",
        )
        u_admin = User(
            id=2,
            telegram_id=5568814893,
            full_name="Администратор",
            phone="+79998887766",
            role="admin",
        )
        session.add_all([u_client, u_admin])

        await session.commit()
        yield session

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture(scope="function")
async def client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
        yield c
    app.dependency_overrides.clear()
