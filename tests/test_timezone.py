import asyncio
import json
import shutil
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

import pytest

from core import booking_service, catalog_service, config, database, slot_service
from core.booking_service import cancel_booking, create_booking
from core.config import settings

FIXED_UTC = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FIXED_UTC.astimezone(tz) if tz is not None else FIXED_UTC.replace(tzinfo=None)


@pytest.mark.parametrize("zone, expected", [
    ("Europe/Moscow", datetime(2026, 11, 20, 18)),
    ("Asia/Vladivostok", datetime(2026, 11, 21, 1)),
])
@pytest.mark.parametrize("module", [slot_service, catalog_service])
def test_salon_clock_uses_selected_timezone(monkeypatch, module, zone, expected):
    monkeypatch.setattr(settings, "salon", {"timezone": zone})
    monkeypatch.setattr(module, "datetime", FrozenDateTime)
    assert module.get_moscow_now() == expected


@pytest.mark.parametrize("module", [slot_service, catalog_service])
def test_invalid_timezone_never_silently_becomes_moscow(monkeypatch, module):
    monkeypatch.setattr(settings, "salon", {"timezone": "Invalid/Salon"})
    with pytest.raises((ValueError, ZoneInfoNotFoundError)):
        module.get_moscow_now()


def test_startup_rejects_invalid_timezone(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"salon": {"timezone": "Invalid/Salon"}}), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", path)
    with pytest.raises(SystemExit):
        config.Settings()


def test_admin_rejects_invalid_timezone_before_mutating_settings(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    original = {"salon": {"timezone": "Europe/Moscow"}}
    path.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setattr(catalog_service, "CONFIG_PATH", path)
    monkeypatch.setattr(settings, "salon", dict(original["salon"]))
    with pytest.raises((ValueError, ZoneInfoNotFoundError)):
        catalog_service.update_salon_settings({"timezone": "Invalid/Salon"})
    assert settings.salon == original["salon"]
    assert json.loads(path.read_text(encoding="utf-8")) == original


@pytest.mark.asyncio
async def test_vladivostok_midnight_slots_and_cancellation_deadline(db_session, monkeypatch):
    monkeypatch.setattr(settings, "salon", {"timezone": "Asia/Vladivostok"})
    monkeypatch.setattr(slot_service, "datetime", FrozenDateTime)
    booking = await create_booking(db_session, 999000101, "Synthetic client", "+70000000000",
                                   1, 2, date(2026, 11, 21), time(10))
    assert await slot_service.get_available_slots(db_session, 1, 2, date(2026, 11, 20)) == []
    # 23:00 UTC is already 09:00 next day in the salon: one hour before the visit.
    monkeypatch.setattr(sys.modules[__name__], "FIXED_UTC",
                        datetime(2026, 11, 20, 23, tzinfo=timezone.utc))
    with pytest.raises(ValueError, match="не позднее"):
        await cancel_booking(db_session, booking.id, 999000101)


@pytest.mark.asyncio
async def test_watchdog_processes_expired_bookings_without_bot(db_session, monkeypatch):
    import bot as bot_main

    monkeypatch.setattr(settings, "salon", {"timezone": "Europe/Moscow", "auto_assign_on_timeout": False})
    booking = await create_booking(
        db_session,
        999000101,
        "Web Only Client",
        "+70000000030",
        0,
        1,
        slot_service.get_moscow_now().date() + timedelta(days=4),
        time(12),
    )
    booking.assignment_deadline = booking_service.get_moscow_now() - timedelta(minutes=5)
    await db_session.commit()

    stop_event = asyncio.Event()

    @asynccontextmanager
    async def one_tick_session():
        try:
            yield db_session
        finally:
            stop_event.set()

    monkeypatch.setattr(database, "get_session", one_tick_session)
    await bot_main.booking_watchdog_loop(None, stop_event)

    await db_session.refresh(booking)
    assert booking.status == "cancelled_by_admin"
    assert booking.assignment_deadline is None


def test_miniapp_date_helpers_follow_salon_timezone():
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js runtime not installed")

    app_js = (Path(__file__).resolve().parents[1] / "miniapp" / "app.js").read_text(encoding="utf-8")
    # Evaluate only the pure helper functions without browser DOM dependencies
    prefix = app_js.split("const tg =", 1)[0]
    script = (
        f"{prefix}\n"
        "globalThis.app = { state: { salonInfo: { salon: { timezone: 'Asia/Vladivostok' } } } };\n"
        "const instant = new Date('2026-11-20T15:00:00.000Z');\n"
        "const today = getLocalDateString(instant);\n"
        "const tomorrow = addDaysToIsoDate(today, 1);\n"
        "globalThis.app.state.salonInfo.salon.timezone = 'Europe/Moscow';\n"
        "const moscowToday = getLocalDateString(instant);\n"
        "console.log(JSON.stringify({ today, tomorrow, moscowToday }));\n"
    )
    env = {"TZ": "America/New_York", "PATH": ""}
    import os
    env.update(os.environ)
    env["TZ"] = "America/New_York"

    res = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=10,
        check=True,
    )
    payload = json.loads(res.stdout)
    assert payload["today"] == "2026-11-21"
    assert payload["tomorrow"]["iso"] == "2026-11-22"
    assert payload["moscowToday"] == "2026-11-20"

