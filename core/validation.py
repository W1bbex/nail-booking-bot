"""Strict date, HH:MM time, and phone validators shared across API boundaries."""

from __future__ import annotations

import re
from datetime import date, datetime, time
from typing import Any

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_HHMM_RE = re.compile(r"^\d{2}:\d{2}$")
_PHONE_ALLOWED_CHARS_RE = re.compile(r"^[0-9+\-\s()]+$")


def parse_strict_date(value: Any) -> date:
    """Parse an ISO YYYY-MM-DD calendar date strictly."""
    if isinstance(value, datetime):
        raise ValueError("Ожидается дата в формате ГГГГ-ММ-ДД без времени")
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValueError("Дата должна быть строкой в формате ГГГГ-ММ-ДД")
    raw = value.strip()
    if not _DATE_RE.fullmatch(raw):
        raise ValueError("Неверный формат даты, ожидается ГГГГ-ММ-ДД")
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError("Некорректная календарная дата") from exc


def parse_strict_time(value: Any) -> time:
    """Parse a strict HH:MM time without seconds or trailing components."""
    if isinstance(value, time):
        if value.second != 0 or value.microsecond != 0:
            raise ValueError("Время должно быть указано в формате ЧЧ:ММ без секунд")
        return value
    if not isinstance(value, str):
        raise ValueError("Время должно быть строкой в формате ЧЧ:ММ")
    raw = value.strip()
    if not _TIME_HHMM_RE.fullmatch(raw):
        raise ValueError("Некорректный формат времени, ожидается ЧЧ:ММ")
    try:
        return datetime.strptime(raw, "%H:%M").time()
    except ValueError as exc:
        raise ValueError("Некорректное значение времени") from exc


def validate_phone_input(value: Any) -> str:
    """Validate and normalize whitespace on a client phone string at API boundaries."""
    if not isinstance(value, str):
        raise ValueError("Телефон должен быть строкой")
    raw = value.strip()
    if len(raw) < 6 or len(raw) > 30:
        raise ValueError("Телефон должен содержать от 6 до 30 символов")
    if not _PHONE_ALLOWED_CHARS_RE.fullmatch(raw):
        raise ValueError("Телефон содержит недопустимые символы")
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) < 6 or len(digits) > 15:
        raise ValueError("Телефон должен содержать от 6 до 15 цифр")
    return raw


def normalize_optional_comment(value: Any, *, max_length: int = 500) -> str | None:
    """Strip optional comment text and enforce maximum length."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Комментарий должен быть строкой")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_length:
        raise ValueError(f"Комментарий не должен превышать {max_length} символов")
    return cleaned
