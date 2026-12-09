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
