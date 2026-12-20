"""Behavioral tests for strict date, time, phone, and comment validators."""

from __future__ import annotations

from datetime import date, time

import pytest

from core.validation import (
    normalize_optional_comment,
    parse_strict_date,
    parse_strict_time,
    validate_phone_input,
)


def test_parse_strict_date_accepts_date_and_iso_string() -> None:
    assert parse_strict_date(date(2026, 5, 10)) == date(2026, 5, 10)
    assert parse_strict_date(" 2026-05-10 ") == date(2026, 5, 10)


@pytest.mark.parametrize("bad_value", [123, "10.05.2026", "2026-02-30", "2026-05-10T10:00"])
def test_parse_strict_date_rejects_invalid_values(bad_value: object) -> None:
    with pytest.raises(ValueError):
        parse_strict_date(bad_value)


def test_parse_strict_date_rejects_datetime_instance() -> None:
    from datetime import datetime

    with pytest.raises(ValueError):
        parse_strict_date(datetime(2026, 5, 10, 12, 0))


def test_parse_strict_time_accepts_hhmm_without_seconds() -> None:
    assert parse_strict_time(time(14, 30)) == time(14, 30)
    assert parse_strict_time(" 09:05 ") == time(9, 5)


@pytest.mark.parametrize("bad_value", [930, time(14, 30, 1), time(14, 30, 0, 5), "9:05", "14:30:00", "25:00"])
def test_parse_strict_time_rejects_invalid_values(bad_value: object) -> None:
    with pytest.raises(ValueError):
        parse_strict_time(bad_value)


def test_validate_phone_input_normalizes_and_rejects_bad_values() -> None:
    assert validate_phone_input("  +7 (999) 123-45-67  ") == "+7 (999) 123-45-67"
    for bad in (123456, "12345", "1" * 31, "+7999abc1234", "+ - () ()"):
        with pytest.raises(ValueError):
            validate_phone_input(bad)
    with pytest.raises(ValueError):
        validate_phone_input("1234567890123456")


def test_normalize_optional_comment_handles_none_blank_and_overflow() -> None:
    assert normalize_optional_comment(None) is None
    assert normalize_optional_comment("   ") is None
    assert normalize_optional_comment("  Френч  ") == "Френч"
    with pytest.raises(ValueError):
        normalize_optional_comment(42)
    with pytest.raises(ValueError):
        normalize_optional_comment("a" * 11, max_length=10)


def test_to_money_handles_none_and_rejects_invalid_or_non_finite_amounts() -> None:
    from decimal import Decimal

    from core.models import to_money

    assert to_money(None) == Decimal("0.00")
    assert to_money("1500.5") == Decimal("1500.50")
    for bad in (float("nan"), float("inf"), "not-a-number", Decimal("Infinity"), Decimal("1e30")):
        with pytest.raises(ValueError):
            to_money(bad)
