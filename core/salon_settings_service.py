from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

import core.config as core_config
from core.config import get_salon_timezone, settings
from core.exceptions import DomainError
from core.logger import setup_logger

logger = setup_logger("salon_settings_service")

_settings_lock = threading.Lock()
_WORKING_HOURS_RANGE_RE = re.compile(
    r"(?<!\d)(\d{1,2}):00\s*(?:до|[-–—])\s*(\d{1,2}):00(?!\d)",
    re.IGNORECASE,
)


class SalonSettingsConflictError(DomainError):
    """Raised when salon settings were modified concurrently before a save."""


def compute_salon_settings_version(
    salon_data: dict[str, Any],
    booking_rules: dict[str, Any],
) -> str:
    """Compute a stable version token for the current salon and booking settings."""
    canonical = json.dumps(
        {"salon": dict(salon_data), "booking_rules": dict(booking_rules)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _extract_target_booking_hours(
    payload: dict[str, Any],
    current_booking: dict[str, Any],
) -> tuple[int, int] | None:
    raw_start = payload.pop("work_start_hour", None)
    raw_end = payload.pop("work_end_hour", None)
    if raw_start is None and raw_end is None:
        raw_hours_text = payload.get("working_hours")
        if isinstance(raw_hours_text, str):
            match = _WORKING_HOURS_RANGE_RE.search(raw_hours_text)
            if match:
                raw_start = int(match.group(1))
                raw_end = int(match.group(2))
    if raw_start is None and raw_end is None:
        return None

    cur_start = int(current_booking.get("work_start_hour", 10))
    cur_end = int(current_booking.get("work_end_hour", 21))
    start_h = cur_start if raw_start is None else raw_start
    end_h = cur_end if raw_end is None else raw_end
    if type(start_h) is not int or type(end_h) is not int:
        raise DomainError("Часы работы должны быть целыми числами")
    if start_h < 0 or start_h > 23 or end_h < 1 or end_h > 23 or start_h >= end_h:
        raise DomainError("Час открытия должен быть меньше часа закрытия (0–23)")
    return start_h, end_h


def _prepare_salon_settings_update(
    salon_data: dict[str, Any],
) -> tuple[dict[str, Any], tuple[int, int] | None]:
    """Validate version, timezone, and working hours under _settings_lock."""
    payload = dict(salon_data)
    expected_version = payload.pop("expected_version", None)
    if "timezone" in payload:
        try:
            get_salon_timezone(payload["timezone"])
        except ValueError as exc:
            raise DomainError(str(exc)) from exc
    if expected_version is not None:
        current_version = compute_salon_settings_version(settings.salon, settings.booking)
        if str(expected_version).strip() != current_version:
            raise SalonSettingsConflictError(
                "Настройки студии уже были изменены. Обновите форму и повторите сохранение."
            )
    target_hours = _extract_target_booking_hours(payload, settings.booking)
    new_salon = dict(settings.salon)
    new_salon.update(payload)
    return new_salon, target_hours


def _write_salon_config_file(
    target_path: Path,
    new_salon: dict[str, Any],
    new_booking: dict[str, Any] | None,
) -> None:
    """Atomically write updated salon and optional booking settings into config.json."""
    raw_config: dict[str, Any] = {}
    if target_path.is_file():
        with open(target_path, encoding="utf-8") as f:
            loaded = json.load(f)
            if not isinstance(loaded, dict):
                raise ValueError("Корень config.json должен быть JSON-объектом")
            raw_config = loaded
    raw_config["salon"] = new_salon
    if new_booking is not None:
        existing_booking = raw_config.get("booking")
        merged_booking = dict(existing_booking) if isinstance(existing_booking, dict) else {}
        merged_booking.update(new_booking)
        raw_config["booking"] = merged_booking

    if target_path.parent:
        target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=target_path.parent, prefix=".config_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(raw_config, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, target_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def validate_salon_settings_update(salon_data: dict[str, Any]) -> dict[str, Any]:
    """Validate and preview studio settings changes without persisting or mutating runtime state."""
    with _settings_lock:
        new_salon, _ = _prepare_salon_settings_update(salon_data)
        return new_salon


def update_salon_settings(
    salon_data: dict[str, Any],
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Validate, atomically persist, and apply studio settings to runtime config."""
    target_path = config_path or core_config.CONFIG_PATH
    if config_path is None and core_config.is_local_preview_enabled() and target_path.name != "preview_config.json":
        target_path = core_config.DATA_DIR / "preview_config.json"

    with _settings_lock:
        new_salon, target_hours = _prepare_salon_settings_update(salon_data)
        new_booking: dict[str, Any] | None = None
        if target_hours is not None:
            new_booking = dict(settings.booking)
            new_booking["work_start_hour"] = target_hours[0]
            new_booking["work_end_hour"] = target_hours[1]
        try:
            _write_salon_config_file(target_path, new_salon, new_booking)
            settings.salon = new_salon
            if new_booking is not None:
                settings.booking = new_booking
            logger.info("Salon settings updated and persisted to config.json")
        except Exception as e:
            logger.error(f"Failed to persist salon settings to config.json: {e}")
            raise
        return dict(new_salon)


def restore_salon_settings(
    prev_salon: dict[str, Any],
    prev_booking: dict[str, Any],
    config_path: Path | None = None,
) -> None:
    """Restore previously saved salon and booking settings after a failed DB timezone rebase."""
    target_path = config_path or core_config.CONFIG_PATH
    if config_path is None and core_config.is_local_preview_enabled() and target_path.name != "preview_config.json":
        target_path = core_config.DATA_DIR / "preview_config.json"
    with _settings_lock:
        _write_salon_config_file(target_path, dict(prev_salon), dict(prev_booking))
        settings.salon = dict(prev_salon)
        settings.booking = dict(prev_booking)
        logger.warning("Restored previous salon settings after failed timezone deadline rebase")
