import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _subprocess_env(base_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["NAIL_BASE_DIR"] = str(base_dir)
    env["PYTHONPATH"] = str(ROOT)
    env.pop("NAIL_CONFIG_PATH", None)
    env.pop("BOT_TOKEN", None)
    return env


def test_importing_core_config_has_no_disk_side_effects(tmp_path: Path):
    code = (
        "import core.config as cfg; "
        "assert cfg.CONFIG_PATH.name == 'config.json'"
    )
    res = subprocess.run(
        [sys.executable, "-u", "-c", code],
        cwd=str(ROOT),
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "logs").exists()
    assert not (tmp_path / "config.json").exists()


def test_lazy_settings_fails_fast_without_config_and_loads_on_demand(tmp_path: Path):
    missing_res = subprocess.run(
        [sys.executable, "-u", "-c", "from core.config import settings; _ = settings.salon"],
        cwd=str(ROOT),
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert missing_res.returncode == 1

    (tmp_path / "config.json").write_text(
        json.dumps({"salon": {"name": "Lazy Studio", "timezone": "Europe/Moscow"}}),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("BOT_TOKEN=987654:LazyTestToken\n", encoding="utf-8")

    ok_res = subprocess.run(
        [
            sys.executable,
            "-u",
            "-c",
            (
                "import json; from core.config import init_config, settings; "
                "s = init_config(); "
                "assert s is settings.ensure_loaded(); "
                "print(json.dumps({'name': settings.salon['name'], 'token': settings.bot_token}))"
            ),
        ],
        cwd=str(ROOT),
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert ok_res.returncode == 0, ok_res.stderr
    payload = json.loads(ok_res.stdout.strip())
    assert payload == {"name": "Lazy Studio", "token": "987654:LazyTestToken"}
    assert (tmp_path / "data").is_dir()


@pytest.mark.asyncio
async def test_init_db_seeds_master_telegram_bindings(tmp_path, monkeypatch):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import core.database as db_mod
    from core.config import settings
    from core.models import Master

    db_file = tmp_path / "seed_bindings.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    temp_engine = create_async_engine(db_url, echo=False)
    temp_maker = async_sessionmaker(temp_engine, expire_on_commit=False)

    monkeypatch.setattr(db_mod, "engine", temp_engine)
    monkeypatch.setattr(db_mod, "async_session_maker", temp_maker)
    monkeypatch.setattr(settings, "database_url", db_url)
    monkeypatch.setattr(
        settings,
        "initial_masters",
        [
            {
                "id": 1,
                "full_name": "Анна Смирнова",
                "specialization": "Маникюр",
                "experience_years": 5,
                "is_active": True,
                "telegram_username": "@anna_nail",
                "telegram_id": 123456789,
            }
        ],
    )
    monkeypatch.setattr(settings, "initial_services", [])

    try:
        await db_mod.init_db()
        async with temp_maker() as session:
            master = (await session.execute(select(Master).where(Master.id == 1))).scalar_one()
            assert master.telegram_username == "anna_nail"
            assert master.telegram_id == 123456789
    finally:
        await temp_engine.dispose()


@pytest.mark.parametrize(
    "booking_cfg",
    [
        {"work_start_hour": 10, "work_end_hour": 24},
        {"work_start_hour": 18, "work_end_hour": 18},
        {"work_start_hour": True, "work_end_hour": 21},
        {"work_start_hour": 10, "work_end_hour": None},
    ],
)
def test_settings_load_rejects_invalid_work_hours(tmp_path: Path, booking_cfg: dict):
    from core.config import Settings

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"salon": {"name": "Studio", "timezone": "Europe/Moscow"}, "booking": booking_cfg}),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc:
        Settings(lazy=True).load(config_path=cfg_path)
    assert exc.value.code == 1


def test_settings_load_accepts_boundary_work_hours(tmp_path: Path):
    from core.config import Settings

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "salon": {"name": "Studio", "timezone": "Europe/Moscow"},
                "booking": {"work_start_hour": 0, "work_end_hour": 23},
            }
        ),
        encoding="utf-8",
    )
    loaded = Settings(lazy=True).load(config_path=cfg_path)
    assert loaded.booking["work_start_hour"] == 0
    assert loaded.booking["work_end_hour"] == 23


def test_local_preview_isolates_database_config_and_enables_demo_admin(tmp_path: Path):
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "salon": {"name": "Live Studio", "timezone": "Europe/Moscow"},
                "admin_telegram_ids": [],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("", encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    live_db = data_dir / "studio.db"
    live_db.write_bytes(b"live-db-sentinel")

    preview_env = _subprocess_env(tmp_path)
    preview_env["NAIL_LOCAL_PREVIEW"] = "1"
    preview_code = (
        "import json; from core.config import PREVIEW_ADMIN_TELEGRAM_ID, init_config; "
        "s = init_config(); "
        "print(json.dumps({'db': str(s.db_path), 'url': s.database_url, 'dev': s.dev_mode, "
        "'demo_admin': s.is_admin(PREVIEW_ADMIN_TELEGRAM_ID)}))"
    )
    res_preview = subprocess.run(
        [sys.executable, "-u", "-c", preview_code],
        cwd=str(ROOT),
        env=preview_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res_preview.returncode == 0, res_preview.stderr
    preview_payload = json.loads(res_preview.stdout.strip())
    assert preview_payload["db"].endswith("preview.db")
    assert preview_payload["url"].endswith("/data/preview.db")
    assert preview_payload["dev"] is True
    assert preview_payload["demo_admin"] is True
    assert live_db.read_bytes() == b"live-db-sentinel"

    # Without NAIL_BASE_DIR, direct NAIL_LOCAL_PREVIEW=1 launch also redirects config & DB away from live root files
    direct_env = os.environ.copy()
    direct_env["PYTHONPATH"] = str(ROOT)
    direct_env["NAIL_LOCAL_PREVIEW"] = "1"
    direct_env.pop("NAIL_BASE_DIR", None)
    direct_env.pop("NAIL_CONFIG_PATH", None)
    res_direct = subprocess.run(
        [
            sys.executable,
            "-u",
            "-c",
            (
                "import json; from core import config as c; "
                "print(json.dumps({'cfg': str(c.CONFIG_PATH), 'db': str(c.DB_PATH)}))"
            ),
        ],
        cwd=str(ROOT),
        env=direct_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res_direct.returncode == 0, res_direct.stderr
    direct_payload = json.loads(res_direct.stdout.strip())
    assert direct_payload["cfg"].replace("\\", "/").endswith("/data/preview_config.json")
    assert direct_payload["db"].replace("\\", "/").endswith("/data/preview.db")

    prod_env = _subprocess_env(tmp_path)
    prod_env.pop("NAIL_LOCAL_PREVIEW", None)
    res_prod = subprocess.run(
        [
            sys.executable,
            "-u",
            "-c",
            (
                "import json; from core.config import PREVIEW_ADMIN_TELEGRAM_ID, init_config; "
                "s = init_config(); "
                "print(json.dumps({'url': s.database_url, 'demo_admin': s.is_admin(PREVIEW_ADMIN_TELEGRAM_ID)}))"
            ),
        ],
        cwd=str(ROOT),
        env=prod_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res_prod.returncode == 0, res_prod.stderr
    prod_payload = json.loads(res_prod.stdout.strip())
    assert prod_payload["url"].endswith("/data/studio.db")
    assert prod_payload["demo_admin"] is False


def test_dotenv_local_preview_isolates_config_and_db_paths(tmp_path: Path):
    (tmp_path / "config.json").write_text(
        json.dumps({"salon": {"name": "Live", "timezone": "Europe/Moscow"}, "admin_telegram_ids": []}),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("NAIL_LOCAL_PREVIEW=1\n", encoding="utf-8")

    res = subprocess.run(
        [
            sys.executable,
            "-u",
            "-c",
            (
                "import json; from core.config import init_config; "
                "s = init_config(); "
                "from core import config as c; "
                "print(json.dumps({'cfg': str(c.CONFIG_PATH), 'db': str(s.db_path), 'dev': s.dev_mode}))"
            ),
        ],
        cwd=str(ROOT),
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout.strip())
    assert payload["cfg"].replace("\\", "/").endswith("/data/preview_config.json")
    assert payload["db"].replace("\\", "/").endswith("/data/preview.db")
    assert payload["dev"] is True


def test_legacy_dev_mode_config_and_env_ignored_without_local_preview(tmp_path: Path):
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "server": {"host": "127.0.0.1", "port": 8080, "dev_mode": True},
                "salon": {"name": "Live Studio", "timezone": "Europe/Moscow"},
                "admin_telegram_ids": [],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("NAIL_DEV_MODE=1\n", encoding="utf-8")

    env = _subprocess_env(tmp_path)
    env.pop("NAIL_LOCAL_PREVIEW", None)
    env["NAIL_DEV_MODE"] = "1"
    res = subprocess.run(
        [
            sys.executable,
            "-u",
            "-c",
            (
                "import json; from core.config import init_config; "
                "s = init_config(); "
                "print(json.dumps({'dev': s.dev_mode, 'db': s.db_path.name}))"
            ),
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout.strip())
    assert payload == {"dev": False, "db": "studio.db"}


def test_config_helper_parsers_and_allowed_origins():
    from core.config import (
        _build_allowed_origins,
        _validate_booking_hours,
        parse_admin_ids,
    )

    assert parse_admin_ids([101, "202", "bad", None, 303]) == [101, 202, 303]
    assert parse_admin_ids("not-a-list") == []

    _validate_booking_hours({"work_start_hour": 0, "work_end_hour": 23})
    for bad in (
        {"work_start_hour": True, "work_end_hour": 21},
        {"work_start_hour": 18, "work_end_hour": 18},
        {"work_start_hour": 10, "work_end_hour": 24},
    ):
        with pytest.raises(ValueError):
            _validate_booking_hours(bad)

    origins = _build_allowed_origins(
        {"allowed_origins": ["https://studio.example.com/", "  "]},
        host="127.0.0.1",
        port=8080,
        public_url="https://bot.example.com/miniapp",
        dev_mode=False,
    )
    assert origins == [
        "http://127.0.0.1:8080",
        "http://localhost:8080",
        "https://bot.example.com",
        "https://studio.example.com",
        "https://web.telegram.org",
    ]


def test_parse_server_port_and_admin_ids_strict_validation():
    from core.config import parse_admin_ids, parse_config_data, parse_server_port

    assert parse_server_port(None) == 8080
    assert parse_server_port(8443) == 8443
    assert parse_server_port("9000") == 9000
    for bad_port in (0, -1, 65536, 8080.9, True, False, "abc", ""):
        with pytest.raises(ValueError):
            parse_server_port(bad_port)

    assert parse_admin_ids([101, "202", True, False, 123.9, 0, -1, "²", "bad", None, 303]) == [101, 202, 303]

    # Pure config parser raises ValueError instead of calling sys.exit
    with pytest.raises(ValueError):
        parse_config_data({"server": {"port": 99999}}, is_preview=False)

