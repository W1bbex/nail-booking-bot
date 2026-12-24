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

from core import config, database, salon_settings_service, slot_service
from core.booking_service import cancel_booking
from core.config import settings
from tests.booking_helpers import create_booking

FIXED_UTC = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FIXED_UTC.astimezone(tz) if tz is not None else FIXED_UTC.replace(tzinfo=None)


@pytest.mark.parametrize("zone, expected", [
    ("Europe/Moscow", datetime(2026, 11, 20, 18)),
    ("Asia/Vladivostok", datetime(2026, 11, 21, 1)),
])
def test_salon_clock_uses_selected_timezone(monkeypatch, zone, expected):
    monkeypatch.setattr(settings, "salon", {"timezone": zone})
    monkeypatch.setattr(config, "datetime", FrozenDateTime)
    assert config.get_salon_now() == expected


def test_invalid_timezone_never_silently_becomes_moscow(monkeypatch):
    monkeypatch.setattr(settings, "salon", {"timezone": "Invalid/Salon"})
    with pytest.raises((ValueError, ZoneInfoNotFoundError)):
        config.get_salon_now()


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
    monkeypatch.setattr(config, "CONFIG_PATH", path)
    monkeypatch.setattr(settings, "salon", dict(original["salon"]))
    with pytest.raises((ValueError, ZoneInfoNotFoundError)):
        salon_settings_service.update_salon_settings({"timezone": "Invalid/Salon"})
    assert settings.salon == original["salon"]
    assert json.loads(path.read_text(encoding="utf-8")) == original


@pytest.mark.asyncio
async def test_vladivostok_midnight_slots_and_cancellation_deadline(db_session, monkeypatch):
    monkeypatch.setattr(settings, "salon", {"timezone": "Asia/Vladivostok"})
    monkeypatch.setattr(config, "datetime", FrozenDateTime)
    booking = (
        await create_booking(
            db_session, 999000101, "Synthetic client", "+70000000000",
            1, 2, date(2026, 11, 21), time(10),
        )
    ).booking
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
    booking = (
        await create_booking(
            db_session,
            999000101,
            "Web Only Client",
            "+70000000030",
            0,
            1,
            config.get_salon_now().date() + timedelta(days=4),
            time(12),
        )
    ).booking
    booking.assignment_deadline = config.get_salon_now() - timedelta(minutes=5)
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

    date_utils_js = (Path(__file__).resolve().parents[1] / "miniapp" / "date_utils.js").read_text(encoding="utf-8")
    # Evaluate only the pure helper functions without browser DOM dependencies
    script = (
        f"{date_utils_js}\n"
        "globalThis.app = { state: { salonInfo: { salon: { timezone: 'Asia/Vladivostok' } } } };\n"
        "const instant = new Date('2026-11-20T15:00:00.000Z');\n"
        "const today = getLocalDateString(instant);\n"
        "const tomorrow = addDaysToIsoDate(today, 1);\n"
        "globalThis.app.state.salonInfo.salon.timezone = 'Europe/Moscow';\n"
        "const moscowToday = getLocalDateString(instant);\n"
        "console.log(JSON.stringify({ today, tomorrow, moscowToday }));\n"
    )
    import os

    env = os.environ.copy()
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



@pytest.mark.asyncio
async def test_timezone_change_preserves_open_deadlines_and_rebases_via_api(client, db_session, tmp_path, monkeypatch):
    from sqlalchemy import select

    from core.booking_expiration_service import process_expired_bookings
    from core.master_actions_service import decline_booking_by_master
    from core.models import Master

    cfg_path = tmp_path / "tz_rebase_config.json"
    cfg_path.write_text(json.dumps({"salon": {"timezone": "Europe/Moscow"}}), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(
        settings,
        "salon",
        {**settings.salon, "timezone": "Europe/Moscow", "timeout_future_minutes": 30, "auto_assign_on_timeout": False},
    )

    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    # T = 2026-11-20 12:00 UTC (15:00 MSK)
    t0_utc = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(sys.modules[__name__], "FIXED_UTC", t0_utc)
    monkeypatch.setattr(config, "datetime", FrozenDateTime)

    b_any = (
        await create_booking(
            db_session,
            999000101,
            "МСК Заявка",
            "+79990001111",
            0,
            1,
            date(2026, 11, 25),
            time(12, 0),
            outbox_event_type=None,
        )
    ).booking
    assert b_any.deadline_tz == "Europe/Moscow"

    b_spec = (
        await create_booking(
            db_session,
            999000101,
            "МСК Отказ",
            "+79990001111",
            masters[0].id,
            1,
            date(2026, 11, 26),
            time(12, 0),
            outbox_event_type=None,
        )
    ).booking
    await decline_booking_by_master(db_session, b_spec.id, 301, enqueue_outbox=False)

    # Switch to Asia/Vladivostok (+7h) 1 minute later (12:01 UTC -> 22:01 VLAT)
    # 1) First test in-memory change via settings (without rebase): deadlines MUST NOT expire after 1 min
    t1_utc = datetime(2026, 11, 20, 12, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(sys.modules[__name__], "FIXED_UTC", t1_utc)
    monkeypatch.setattr(settings, "salon", {**settings.salon, "timezone": "Asia/Vladivostok"})
    assert await process_expired_bookings(db_session, None) == 0

    # 2) Restore Moscow, switch via PUT /api/admin/salon -> deadlines rebase in DB cleanly to Vladivostok (+7h)
    monkeypatch.setattr(settings, "salon", {**settings.salon, "timezone": "Europe/Moscow"})
    res = await client.put(
        "/api/admin/salon",
        json={"timezone": "Asia/Vladivostok"},
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res.status_code == 200
    await db_session.refresh(b_any)
    await db_session.refresh(b_spec)
    assert b_any.deadline_tz == "Asia/Vladivostok"
    assert b_any.assignment_deadline == datetime(2026, 11, 20, 22, 30)
    assert b_spec.client_reassign_deadline == datetime(2026, 11, 20, 22, 10)


@pytest.mark.asyncio
async def test_timezone_change_failure_preserves_config_and_allows_idempotent_retry(
    client, db_session, monkeypatch
):
    from sqlalchemy import select

    import api.routes_admin_salon as routes_salon
    from core import config
    from core.booking_deadlines import is_deadline_expired, rebase_active_deadlines_for_timezone
    from core.config import settings
    from core.models import Master
    from tests.booking_helpers import create_booking

    monkeypatch.setattr(
        settings,
        "salon",
        {**settings.salon, "timezone": "Europe/Moscow", "timeout_future_minutes": 30},
    )
    masters = list((await db_session.execute(select(Master).order_by(Master.id))).scalars())
    masters[0].telegram_id = 301
    await db_session.commit()

    # T = 2026-11-20 12:00 UTC (15:00 MSK)
    t0_utc = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(sys.modules[__name__], "FIXED_UTC", t0_utc)
    monkeypatch.setattr(config, "datetime", FrozenDateTime)

    b = (
        await create_booking(
            db_session,
            999000101,
            "МСК Заявка",
            "+79990001111",
            0,
            1,
            date(2026, 11, 25),
            time(12, 0),
            outbox_event_type=None,
        )
    ).booking
    # Simulate legacy booking row with deadline_tz=None (15:30 MSK)
    b.deadline_tz = None
    await db_session.commit()

    async def _fail_rebase(*_args, **_kwargs):
        raise RuntimeError("Simulated DB failure during rebase")

    monkeypatch.setattr(routes_salon, "rebase_active_deadlines_for_timezone", _fail_rebase)
    res_fail = await client.put(
        "/api/admin/salon",
        json={"timezone": "Asia/Vladivostok"},
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_fail.status_code == 500
    assert settings.salon["timezone"] == "Europe/Moscow"
    assert is_deadline_expired(b.assignment_deadline, b.deadline_tz) is False

    # Retry the exact same PUT once DB recovers -> completes rebase cleanly
    monkeypatch.setattr(routes_salon, "rebase_active_deadlines_for_timezone", rebase_active_deadlines_for_timezone)
    res_ok = await client.put(
        "/api/admin/salon",
        json={"timezone": "Asia/Vladivostok"},
        headers={"X-Dev-User-Id": "5568814893"},
    )
    assert res_ok.status_code == 200
    assert settings.salon["timezone"] == "Asia/Vladivostok"
    await db_session.refresh(b)
    assert b.deadline_tz == "Asia/Vladivostok"
    assert b.assignment_deadline == datetime(2026, 11, 20, 22, 30)
    assert is_deadline_expired(b.assignment_deadline, b.deadline_tz) is False


@pytest.mark.asyncio
async def test_spring_gap_slot_is_not_offered_or_bookable(db_session, monkeypatch):
    from sqlalchemy import select

    from core.models import Service

    monkeypatch.setattr(settings, "salon", {**settings.salon, "timezone": "Europe/Berlin"})
    monkeypatch.setattr(settings, "booking", {**settings.booking, "work_start_hour": 0})
    monkeypatch.setattr(config, "datetime", FrozenDateTime)
    day = date(2026, 3, 29)
    monkeypatch.setattr(sys.modules[__name__], "FIXED_UTC", datetime(2026, 3, 28, 12, tzinfo=timezone.utc))
    service = (await db_session.execute(select(Service).where(Service.id == 1))).scalar_one()
    service.duration_minutes = 90
    await db_session.commit()
    slots = await slot_service.get_available_slots(db_session, 1, 1, day)
    starts = {slot["start_time"] for slot in slots}
    assert "01:30" not in starts
    assert "03:00" in starts
    with pytest.raises(ValueError, match="перевода часов"):
        await create_booking(db_session, 999000101, "Synthetic", "+79990001111", 1, 1, day, time(1, 30))


@pytest.mark.asyncio
async def test_midnight_overflow_reports_working_hours_not_dst(db_session, monkeypatch):
    monkeypatch.setattr(settings, "salon", {**settings.salon, "timezone": "Europe/Moscow"})
    monkeypatch.setattr(config, "datetime", FrozenDateTime)
    monkeypatch.setattr(sys.modules[__name__], "FIXED_UTC", datetime(2026, 3, 28, 12, tzinfo=timezone.utc))
    with pytest.raises(ValueError, match="рабочего графика"):
        await create_booking(
            db_session, 999000101, "Synthetic", "+79990001111", 1, 1, date(2026, 3, 29), time(23, 30)
        )


@pytest.mark.asyncio
async def test_timezone_rebase_preserves_second_fall_back_occurrence(db_session, monkeypatch):
    from core.booking_deadlines import is_deadline_expired, rebase_active_deadlines_for_timezone

    monkeypatch.setattr(settings, "salon", {**settings.salon, "timezone": "Europe/Moscow"})
    monkeypatch.setattr(config, "datetime", FrozenDateTime)
    monkeypatch.setattr(sys.modules[__name__], "FIXED_UTC", datetime(2026, 10, 24, 12, tzinfo=timezone.utc))
    booking = (
        await create_booking(
            db_session, 999000101, "Synthetic", "+79990001111",
            0, 1, date(2026, 10, 25), time(12), outbox_event_type=None,
        )
    ).booking
    booking.assignment_deadline = datetime(2026, 10, 25, 4, 30)
    await db_session.commit()
    await rebase_active_deadlines_for_timezone(db_session, "Europe/Moscow", "Europe/Berlin")
    await db_session.refresh(booking)
    monkeypatch.setattr(settings, "salon", {**settings.salon, "timezone": "Europe/Berlin"})
    for now in (datetime(2026, 10, 25, 2, 45), datetime(2026, 10, 25, 2, 29, fold=1)):
        assert not is_deadline_expired(booking.assignment_deadline, booking.deadline_tz, now)
    assert is_deadline_expired(
        booking.assignment_deadline, booking.deadline_tz, datetime(2026, 10, 25, 2, 30, fold=1),
    )


@pytest.mark.asyncio
async def test_decline_reassign_window_last_ten_elapsed_minutes_in_second_fold(db_session, monkeypatch):
    from sqlalchemy import select

    from core.booking_deadlines import is_deadline_expired
    from core.master_actions_service import decline_booking_by_master
    from core.models import Master

    monkeypatch.setattr(settings, "salon", {**settings.salon, "timezone": "Europe/Berlin"})
    monkeypatch.setattr(config, "datetime", FrozenDateTime)
    day = date(2026, 10, 25)
    monkeypatch.setattr(sys.modules[__name__], "FIXED_UTC", datetime(2026, 10, 25, 1, 5, tzinfo=timezone.utc))
    master = (await db_session.execute(select(Master).where(Master.id == 1))).scalar_one()
    master.telegram_id = 301
    await db_session.commit()
    booking = (
        await create_booking(
            db_session, 999000101, "Synthetic", "+79990001111",
            1, 1, day, time(12), outbox_event_type=None,
        )
    ).booking
    result = await decline_booking_by_master(db_session, booking.id, 301, enqueue_outbox=False)
    assert result.ok
    await db_session.refresh(booking)
    assert booking.status == "awaiting_client_choice"
    assert not is_deadline_expired(
        booking.client_reassign_deadline, booking.deadline_tz, datetime(2026, 10, 25, 2, 14, fold=1)
    )
    assert is_deadline_expired(
        booking.client_reassign_deadline, booking.deadline_tz, datetime(2026, 10, 25, 2, 15, fold=1)
    )


def test_assignment_timeout_uses_elapsed_minutes_through_spring_gap(monkeypatch):
    from core.booking_service import calculate_assignment_deadline

    monkeypatch.setattr(
        settings, "salon", {**settings.salon, "timezone": "Europe/Berlin", "timeout_today_minutes": 20}
    )
    stored = calculate_assignment_deadline(
        date(2026, 3, 29), time(12), now_salon=datetime(2026, 3, 29, 1, 50)
    )
    assert stored == (datetime(2026, 3, 29, 3, 10), "Europe/Berlin")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "awaiting_client_choice"])
@pytest.mark.parametrize("utc_hour", [0, 1])
async def test_watchdog_bounds_fall_back_candidates(db_session, monkeypatch, status, utc_hour):
    from unittest.mock import AsyncMock

    from core import booking_expiration_service as watchdog
    from core.models import Booking

    day = date(2026, 10, 25)
    monkeypatch.setattr(settings, "salon", {**settings.salon, "timezone": "Europe/Berlin"})
    monkeypatch.setattr(config, "datetime", FrozenDateTime)
    monkeypatch.setattr(sys.modules[__name__], "FIXED_UTC", datetime(2026, 10, 25, utc_hour, 10, tzinfo=timezone.utc))
    template = (await create_booking(
        db_session, 999000101, "Synthetic", "+79990001111", 1, 1, day, time(12),
        outbox_event_type=None,
    )).booking
    template.status = "completed"

    def candidate(index, deadline, zone):
        return Booking(
            client_user_id=template.client_user_id, master_id=template.master_id, service_id=template.service_id,
            booking_date=day + timedelta(days=index), start_time=time(10), end_time=time(11),
            status=status, deadline_tz=zone,
            assignment_deadline=deadline if status == "pending" else None,
            client_reassign_deadline=deadline if status != "pending" else None,
        )

    earlier = candidate(1, datetime(2026, 10, 25, 2, 5), None)
    first_fold_later = candidate(2, datetime(2026, 10, 25, 2, 55), "Europe/Berlin")
    utc_future = candidate(3, datetime(2026, 10, 25, 1, 20), "UTC")
    not_due = candidate(4, datetime(2026, 10, 25, 3, 5), "Europe/Berlin")
    backlog = [candidate(i, datetime(2026, 10, 26), "Europe/Berlin" if i % 2 else "UTC")
               for i in range(5, 205)]
    db_session.add_all([earlier, first_fold_later, utc_future, not_due, *backlog])
    await db_session.commit()

    reload_booking = AsyncMock(wraps=watchdog.get_booking_with_relations)
    process = AsyncMock(return_value=(True, None))
    monkeypatch.setattr(watchdog, "get_booking_with_relations", reload_booking)
    monkeypatch.setattr(watchdog, "_process_expired_pending_booking", process)
    monkeypatch.setattr(watchdog, "_process_expired_awaiting_booking", process)

    expected_due = {earlier.id, first_fold_later.id} if utc_hour == 1 else {earlier.id}
    assert await watchdog.process_expired_bookings(db_session, None) == len(expected_due)
    assert {call.args[1].id for call in process.await_args_list} == expected_due
    loaded = {call.args[1] for call in reload_booking.await_args_list}
    assert expected_due <= loaded <= expected_due | {not_due.id}


def test_get_client_cancel_block_reason_uses_utc_across_dst(monkeypatch):
    from core.booking_service import get_client_cancel_block_reason
    from core.config import settings
    from core.models import Booking

    monkeypatch.setitem(settings.salon, "timezone", "Europe/Berlin")
    monkeypatch.setitem(settings.booking, "allow_client_cancel_hours", 2)

    # Spring forward 2026-03-29: 01:30 CET (00:30 UTC) -> 04:00 CEST (02:00 UTC) = 1.5 real hours
    spring_booking = Booking(
        booking_date=date(2026, 3, 29),
        start_time=time(4, 0),
        end_time=time(5, 0),
        status="confirmed",
    )
    assert (
        get_client_cancel_block_reason(spring_booking, now_salon=datetime(2026, 3, 29, 1, 30))
        is not None
    )

    # Fall back 2026-10-25: 01:30 CEST (23:30 UTC prev day) -> 03:30 CET (02:30 UTC) = 3.0 real hours
    monkeypatch.setitem(settings.booking, "allow_client_cancel_hours", 3)
    fall_booking = Booking(
        booking_date=date(2026, 10, 25),
        start_time=time(3, 30),
        end_time=time(4, 30),
        status="confirmed",
    )
    assert (
        get_client_cancel_block_reason(fall_booking, now_salon=datetime(2026, 10, 25, 1, 30))
        is None
    )

