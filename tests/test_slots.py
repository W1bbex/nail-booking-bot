from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_salon_now, settings
from core.models import Master
from core.schedule_service import block_time_interval, get_masters_sorted_by_daily_load
from core.slot_service import get_available_slots
from tests.booking_helpers import create_booking


@pytest.mark.asyncio
async def test_slot_calculation_respects_service_duration(db_session: AsyncSession):
    # Service 2: 30 min duration
    target_date = date.today() + timedelta(days=2)
    slots_30m = await get_available_slots(
        session=db_session,
        master_id=1,
        service_id=2,  # 30 min
        target_date=target_date,
        now_override=datetime.combine(target_date - timedelta(days=1), time(10, 0)),
    )
    assert len(slots_30m) > 0
    # Between 10:00 and 21:00 with 30m steps: 22 slots for 30m service
    assert slots_30m[0]["start_time"] == "10:00"
    assert slots_30m[0]["end_time"] == "10:30"
    assert slots_30m[-1]["start_time"] == "20:30"
    assert slots_30m[-1]["end_time"] == "21:00"

    # Service 1: 90 min duration (requires 3 consecutive 30m blocks)
    slots_90m = await get_available_slots(
        session=db_session,
        master_id=1,
        service_id=1,  # 90 min
        target_date=target_date,
        now_override=datetime.combine(target_date - timedelta(days=1), time(10, 0)),
    )
    assert len(slots_90m) > 0
    assert slots_90m[0]["start_time"] == "10:00"
    assert slots_90m[0]["end_time"] == "11:30"
    # Last slot can only start at 19:30 so it ends at 21:00
    assert slots_90m[-1]["start_time"] == "19:30"
    assert slots_90m[-1]["end_time"] == "21:00"


@pytest.mark.asyncio
async def test_existing_booking_excludes_overlapping_slots(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=3)

    # Book 14:00 to 15:30 (90 min)
    await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Дарья",
        client_phone="+79991112233",
        master_id=1,
        service_id=1,  # 90 min
        booking_date=target_date,
        start_time=time(14, 0),
    )

    # Check available 60 min slots (Service 3)
    slots = await get_available_slots(
        session=db_session,
        master_id=1,
        service_id=3,  # 60 min
        target_date=target_date,
        now_override=datetime.combine(target_date - timedelta(days=1), time(10, 0)),
    )
    start_times = [s["start_time"] for s in slots]

    # Slot 13:00-14:00 ends at 14:00 -> NO overlap, should be AVAILABLE
    assert "13:00" in start_times
    # Slot 13:30-14:30 overlaps with 14:00-15:30 -> MUST NOT BE AVAILABLE
    assert "13:30" not in start_times
    # Slot 14:00-15:00 overlaps -> MUST NOT BE AVAILABLE
    assert "14:00" not in start_times
    # Slot 14:30-15:30 overlaps -> MUST NOT BE AVAILABLE
    assert "14:30" not in start_times
    # Slot 15:00-16:00 overlaps with 15:00-15:30 -> MUST NOT BE AVAILABLE
    assert "15:00" not in start_times
    # Slot 15:30-16:30 starts at 15:30 -> NO overlap, should be AVAILABLE
    assert "15:30" in start_times


@pytest.mark.asyncio
async def test_blocked_interval_excludes_slots(db_session: AsyncSession):
    target_date = date.today() + timedelta(days=4)

    # Block 13:00 to 14:00 (lunch) for Master 1
    await block_time_interval(
        session=db_session,
        master_id=1,
        block_date=target_date,
        start_time=time(13, 0),
        end_time=time(14, 0),
        reason="Обед мастера",
    )

    slots = await get_available_slots(
        session=db_session,
        master_id=1,
        service_id=2,  # 30 min
        target_date=target_date,
        now_override=datetime.combine(target_date - timedelta(days=1), time(10, 0)),
    )
    start_times = [s["start_time"] for s in slots]

    assert "12:30" in start_times  # 12:30-13:00 free
    assert "13:00" not in start_times  # blocked
    assert "13:30" not in start_times  # blocked
    assert "14:00" in start_times  # 14:00-14:30 free


@pytest.mark.asyncio
async def test_any_master_slots_bounded_queries_and_matches_per_master(db_session: AsyncSession):
    # Add 3 active masters (5 active total) plus 1 inactive master that must be ignored
    extra_masters = [
        Master(id=3, full_name="Мария Лебедева", specialization="Мастер", experience_years=2, is_active=True),
        Master(id=4, full_name="Елена Новикова", specialization="Мастер", experience_years=4, is_active=True),
        Master(id=5, full_name="Ольга Соколова", specialization="Топ-мастер", experience_years=6, is_active=True),
        Master(id=6, full_name="Архивный Мастер", specialization="Мастер", experience_years=1, is_active=False),
    ]
    db_session.add_all(extra_masters)
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=3)
    now_override = datetime.combine(target_date - timedelta(days=1), time(10, 0))

    # Master 1: 2 bookings (highest daily load)
    await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Дарья",
        client_phone="+79991112233",
        master_id=1,
        service_id=3,  # 60 min
        booking_date=target_date,
        start_time=time(11, 0),
    )
    await create_booking(
        session=db_session,
        client_telegram_id=999000101,
        client_name="Дарья",
        client_phone="+79991112233",
        master_id=1,
        service_id=3,
        booking_date=target_date,
        start_time=time(14, 0),
    )
    # Master 2: 1 booking (different client to avoid same-client overlap guard)
    await create_booking(
        session=db_session,
        client_telegram_id=999000202,
        client_name="Алина",
        client_phone="+79992223344",
        master_id=2,
        service_id=3,
        booking_date=target_date,
        start_time=time(11, 0),
    )
    # Masters 3, 4, 5 have 0 bookings; block 10:00-10:30 for Master 3 so Master 4 upgrades 10:00,
    # and block 11:00-12:00 for Masters 3, 4, 5 so 11:00 is unavailable for ALL masters.
    await block_time_interval(
        session=db_session,
        master_id=3,
        block_date=target_date,
        start_time=time(10, 0),
        end_time=time(10, 30),
        reason="Утренний перерыв",
    )
    for mid in (3, 4, 5):
        await block_time_interval(
            session=db_session,
            master_id=mid,
            block_date=target_date,
            start_time=time(11, 0),
            end_time=time(12, 0),
            reason="Обучение",
        )

    sync_engine = getattr(db_session.get_bind(), "sync_engine", db_session.get_bind())
    executed_sql: list[str] = []

    def _count_queries(_conn, _cursor, statement, _parameters, _context, _executemany):
        executed_sql.append(statement)

    event.listen(sync_engine, "before_cursor_execute", _count_queries)
    try:
        any_slots_with_unavail = await get_available_slots(
            session=db_session,
            master_id=0,
            service_id=3,  # 60 min
            target_date=target_date,
            now_override=now_override,
            include_unavailable=True,
        )
        queries_with_zero = list(executed_sql)
        executed_sql.clear()

        any_slots_avail_only = await get_available_slots(
            session=db_session,
            master_id=None,
            service_id=3,
            target_date=target_date,
            now_override=now_override,
            include_unavailable=False,
        )
        queries_with_none = list(executed_sql)
    finally:
        event.remove(sync_engine, "before_cursor_execute", _count_queries)

    assert len(queries_with_zero) <= 6, f"Expected <= 6 queries, got {len(queries_with_zero)}: {queries_with_zero}"
    assert len(queries_with_none) <= 6, f"Expected <= 6 queries, got {len(queries_with_none)}: {queries_with_none}"

    # Build expected result via individual per-master calculations in load-priority order
    ordered_masters = await get_masters_sorted_by_daily_load(db_session, target_date)
    assert [m.id for m in ordered_masters] == [3, 4, 5, 2, 1]

    expected_map: dict[str, dict] = {}
    for m in ordered_masters:
        per_master = await get_available_slots(
            session=db_session,
            master_id=m.id,
            service_id=3,
            target_date=target_date,
            now_override=now_override,
            include_unavailable=True,
        )
        for s in per_master:
            st = s["start_time"]
            is_avail = s.get("available", True)
            if st not in expected_map:
                entry = dict(s)
                entry["master_id"] = m.id if is_avail else 0
                entry["master_name"] = m.full_name if is_avail else ""
                expected_map[st] = entry
            elif is_avail and not expected_map[st].get("available", True):
                entry = dict(s)
                entry["master_id"] = m.id
                entry["master_name"] = m.full_name
                expected_map[st] = entry

    expected_all = [expected_map[k] for k in sorted(expected_map.keys())]
    assert any_slots_with_unavail == expected_all
    assert any_slots_avail_only == [s for s in expected_all if s["available"]]

    by_time = {s["start_time"]: s for s in any_slots_with_unavail}
    # 10:00 is blocked for Master 3 (least loaded), so Master 4 upgrades it to available
    assert by_time["10:00"]["available"] is True
    assert by_time["10:00"]["master_id"] == 4
    # 11:00 is unavailable across all 5 active masters
    assert by_time["11:00"]["available"] is False
    assert by_time["11:00"]["master_id"] == 0
    assert by_time["11:00"]["master_name"] == ""
    assert "11:00" not in {s["start_time"] for s in any_slots_avail_only}
    # 16:00 is free for everyone -> assigned to least-loaded Master 3
    assert by_time["16:00"]["available"] is True
    assert by_time["16:00"]["master_id"] == 3


@pytest.mark.asyncio
async def test_any_master_validates_step_and_horizon_before_master_queries(db_session: AsyncSession, monkeypatch):
    sync_engine = getattr(db_session.get_bind(), "sync_engine", db_session.get_bind())
    executed_sql: list[str] = []

    def _count_queries(_conn, _cursor, statement, _parameters, _context, _executemany):
        executed_sql.append(statement)

    beyond_horizon = get_salon_now().date() + timedelta(days=int(settings.booking.get("horizon_days", 14)) + 5)

    event.listen(sync_engine, "before_cursor_execute", _count_queries)
    try:
        slots = await get_available_slots(db_session, master_id=0, service_id=1, target_date=beyond_horizon)
        assert slots == []
        assert len(executed_sql) == 1

        executed_sql.clear()
        monkeypatch.setattr(settings, "booking", {**settings.booking, "slot_step_minutes": 0})
        with pytest.raises(ValueError, match="slot_step_minutes"):
            await get_available_slots(
                db_session,
                master_id=0,
                service_id=1,
                target_date=get_salon_now().date() + timedelta(days=1),
            )
        assert len(executed_sql) == 1
    finally:
        event.remove(sync_engine, "before_cursor_execute", _count_queries)


@pytest.mark.asyncio
async def test_slots_for_past_date_returns_empty(db_session: AsyncSession):
    yesterday = date.today() - timedelta(days=1)
    slots = await get_available_slots(
        session=db_session,
        master_id=1,
        service_id=2,
        target_date=yesterday,
    )
    assert slots == [], "Slots for past dates must be strictly empty"


@pytest.mark.asyncio
async def test_slot_offered_with_45_minute_step_can_be_booked(db_session: AsyncSession, monkeypatch):
    monkeypatch.setattr(settings, "booking", {**settings.booking, "slot_step_minutes": 45})
    day = get_salon_now().date() + timedelta(days=3)
    slots = await get_available_slots(db_session, 1, 1, day)
    assert "11:30" in [slot["start_time"] for slot in slots]
    booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=441122,
            client_name="Client",
            client_phone="+79990000000",
            master_id=1,
            service_id=1,
            booking_date=day,
            start_time=time(11, 30),
        )
    ).booking
    assert booking.start_time == time(11, 30)


@pytest.mark.asyncio
async def test_working_hours_update_syncs_slot_availability_and_validation(client, db_session):
    headers = {"X-Dev-User-Id": "5568814893"}

    # 1. Invalid hours range must fail validation
    bad_res = await client.put(
        "/api/admin/salon",
        json={"work_start_hour": 19, "work_end_hour": 12},
        headers=headers,
    )
    assert bad_res.status_code == 400

    # 2. Updating working_hours text updates effective slot window & booking validation
    res = await client.put(
        "/api/admin/salon",
        json={"working_hours": "Ежедневно с 10:00 до 18:00"},
        headers=headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["booking_rules"]["work_start_hour"] == 10
    assert body["booking_rules"]["work_end_hour"] == 18

    day = (get_salon_now().date() + timedelta(days=3)).strftime("%Y-%m-%d")
    slots_res = await client.get(
        f"/api/slots?master_id=1&service_id=2&date={day}",
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert slots_res.status_code == 200
    slot_starts = [s["start_time"] for s in slots_res.json()]
    assert "17:30" in slot_starts
    assert all(st < "18:00" for st in slot_starts)

    late_res = await client.post(
        "/api/bookings",
        json={
            "master_id": 1,
            "service_id": 2,
            "date": day,
            "start_time": "19:00",
            "client_name": "Марина",
            "client_phone": "+79991112233",
        },
        headers={"X-Dev-User-Id": "999000101"},
    )
    assert late_res.status_code == 400


@pytest.mark.asyncio
async def test_block_time_interval_raises_value_error_for_nonexistent_master(db_session):
    """Verify that blocking an interval for an invalid master raises a clear ValueError instead of DB error."""
    target_date = get_salon_now().date() + timedelta(days=4)
    with pytest.raises(ValueError, match="не найден или деактивирован"):
        await block_time_interval(
            session=db_session,
            master_id=999999,
            block_date=target_date,
            start_time=time(17, 0),
            end_time=time(18, 0),
            admin_telegram_id=5568814893,
        )


@pytest.mark.asyncio
async def test_batch_block_all_masters_atomic_rollback_on_conflict(db_session):
    """Verify salon-wide interval blocking is atomic: if any master has a conflict, no intervals are committed."""
    from sqlalchemy import select

    from core.models import BlockedInterval
    from core.schedule_service import block_all_masters_time_interval

    m1 = await db_session.get(Master, 1)
    m2 = await db_session.get(Master, 2)
    m1.is_active = True
    m2.is_active = True
    await db_session.commit()

    target_date = get_salon_now().date() + timedelta(days=4)
    b2 = (
        await create_booking(
            session=db_session,
            client_telegram_id=888117,
            client_name="Клиент 7",
            client_phone="+79991112233",
            master_id=2,
            service_id=1,
            booking_date=target_date,
            start_time=time(17, 0),
        )
    ).booking
    b2.status = "confirmed"
    await db_session.commit()

    with pytest.raises(ValueError, match="уже есть активная запись"):
        await block_all_masters_time_interval(
            session=db_session,
            block_date=target_date,
            start_time=time(17, 0),
            end_time=time(18, 0),
            reason="Санитарный час",
            admin_telegram_id=5568814893,
        )

    res = await db_session.execute(
        select(BlockedInterval).where(
            BlockedInterval.booking_date == target_date,
            BlockedInterval.start_time == time(17, 0),
        )
    )
    assert len(res.scalars().all()) == 0, "No partial intervals should be persisted on conflict"


def test_update_salon_settings_concurrent_threads_do_not_lose_updates(tmp_path, monkeypatch):
    import json
    import threading
    import time as time_mod
    from concurrent.futures import ThreadPoolExecutor

    import core.salon_settings_service as salon_svc

    cfg_path = tmp_path / "salon_concurrent.json"
    cfg_path.write_text(json.dumps({"salon": dict(salon_svc.settings.salon)}), encoding="utf-8")

    orig_json_load = salon_svc.json.load
    load_count = 0
    count_lock = threading.Lock()

    def slow_json_load(fp):
        nonlocal load_count
        with count_lock:
            load_count += 1
        time_mod.sleep(0.05)
        return orig_json_load(fp)

    monkeypatch.setattr(salon_svc.json, "load", slow_json_load)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(salon_svc.update_salon_settings, {"address": "Ул. Первая, 1"}, cfg_path)
        f2 = pool.submit(salon_svc.update_salon_settings, {"phone": "+7 (999) 777-88-99"}, cfg_path)
        f1.result()
        f2.result()

    persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert load_count == 2
    assert persisted["salon"]["address"] == "Ул. Первая, 1"
    assert persisted["salon"]["phone"] == "+7 (999) 777-88-99"
    assert salon_svc.settings.salon["address"] == "Ул. Первая, 1"
    assert salon_svc.settings.salon["phone"] == "+7 (999) 777-88-99"


def test_update_salon_settings_replaces_dict_without_empty_window(tmp_path, monkeypatch):
    import json
    import threading
    import time as time_mod

    import core.salon_settings_service as salon_svc

    cfg_path = tmp_path / "salon_atomic_read.json"
    cfg_path.write_text(json.dumps({"salon": {"name": "Initial Studio"}}), encoding="utf-8")
    monkeypatch.setattr(salon_svc.settings, "salon", {"name": "Initial Studio"})

    seen_empty = False
    stop_flag = threading.Event()

    def reader():
        nonlocal seen_empty
        while not stop_flag.is_set():
            snap = dict(salon_svc.settings.salon)
            if "name" not in snap:
                seen_empty = True
                break
            time_mod.sleep(0)

    t = threading.Thread(target=reader)
    t.start()
    try:
        for i in range(15):
            salon_svc.update_salon_settings({"name": f"Studio {i}"}, cfg_path)
    finally:
        stop_flag.set()
        t.join(timeout=5)

    assert seen_empty is False


@pytest.mark.asyncio
async def test_slots_enforce_min_lead_time_across_midnight(db_session, monkeypatch):
    from datetime import date, datetime, time, timedelta

    from core.config import settings
    from core.slot_service import get_available_slots
    from tests.booking_helpers import create_booking

    today = date(2026, 12, 10)
    tomorrow = today + timedelta(days=1)
    now_late = datetime.combine(today, time(23, 50))

    monkeypatch.setitem(settings.booking, "work_start_hour", 0)
    monkeypatch.setitem(settings.booking, "work_end_hour", 4)
    monkeypatch.setitem(settings.booking, "min_lead_minutes", 30)
    monkeypatch.setitem(settings.booking, "slot_step_minutes", 30)
    monkeypatch.setattr("core.slot_service.get_salon_now", lambda: now_late)
    monkeypatch.setattr("core.booking_service.get_salon_now", lambda: now_late)

    slots = await get_available_slots(db_session, master_id=1, service_id=2, target_date=tomorrow)
    start_times = {s["start_time"] for s in slots if s.get("available", True)}
    assert "00:00" not in start_times
    assert "00:30" in start_times

    with pytest.raises(ValueError, match="минимум за 30 минут"):
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Ночной Клиент",
            client_phone="+79991112233",
            master_id=1,
            service_id=2,
            booking_date=tomorrow,
            start_time=time(0, 0),
        )

    ok_booking = (
        await create_booking(
            session=db_session,
            client_telegram_id=999000101,
            client_name="Ночной Клиент",
            client_phone="+79991112233",
            master_id=1,
            service_id=2,
            booking_date=tomorrow,
            start_time=time(0, 30),
        )
    ).booking
    assert ok_booking.id is not None


def test_classify_slot_conflict_precedence():
    from types import SimpleNamespace

    from core.slot_service import _classify_slot_conflict

    booking = SimpleNamespace(start_time=time(12, 0), end_time=time(13, 0))
    blk = SimpleNamespace(start_time=time(12, 0), end_time=time(14, 0))

    assert _classify_slot_conflict(time(12, 0), time(13, 0), [booking], [blk], None) == "booked"
    assert _classify_slot_conflict(time(13, 0), time(14, 0), [booking], [blk], None) == "break"
    assert _classify_slot_conflict(time(15, 0), time(16, 0), [], [], {time(15, 0)}) == "booked"
    assert _classify_slot_conflict(time(16, 0), time(17, 0), [booking], [blk], {time(15, 0)}) is None


@pytest.mark.asyncio
async def test_any_master_booking_avoids_full_day_get_available_slots(db_session, monkeypatch):
    from core import booking_guards
    from core.config import get_salon_now
    from core.schedule_service import block_time_interval
    from tests.booking_helpers import create_booking

    target_date = get_salon_now().date() + timedelta(days=4)
    await block_time_interval(
        db_session, master_id=1, block_date=target_date, start_time=time(12, 0), end_time=time(14, 0), reason="Обед"
    )

    def _forbidden_full_scan(*_args, **_kwargs):
        raise AssertionError("resolve_booking_master must not call full-day get_available_slots")

    if hasattr(booking_guards, "get_available_slots"):
        monkeypatch.setattr(booking_guards, "get_available_slots", _forbidden_full_scan)

    res = await create_booking(
        db_session,
        999000505,
        "Любой Клиент",
        "+79990005505",
        master_id=0,
        service_id=1,
        booking_date=target_date,
        start_time=time(12, 0),
    )
    assert res.booking.master_id == 2

