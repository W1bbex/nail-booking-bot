import sqlite3
from datetime import time
from typing import Optional

from sqlalchemy.exc import IntegrityError

from core.exceptions import BookingConflictError


def sqlite_error_name(exc: IntegrityError) -> Optional[str]:
    """Return the SQLite extended error name from an IntegrityError when present."""
    return getattr(getattr(exc, "orig", None), "sqlite_errorname", None)


def matches_sqlite_constraint(error: IntegrityError, code: int, detail: str) -> bool:
    """Match the driver error without reading the SQL statement or its parameters."""
    original = error.orig
    return (
        isinstance(original, sqlite3.IntegrityError)
        and getattr(original, "sqlite_errorcode", None) == code
        and str(original) == detail
    )


def is_client_overlap_integrity_error(exc: IntegrityError) -> bool:
    """Return True when IntegrityError was raised by the client-overlap SQLite trigger."""
    return matches_sqlite_constraint(
        exc, sqlite3.SQLITE_CONSTRAINT_TRIGGER, "BOOKING_CLIENT_INTERVAL_OVERLAP"
    )


def is_active_slot_integrity_error(exc: IntegrityError) -> bool:
    """Return True when IntegrityError came from master slot overlap trigger or unique index."""
    return (
        matches_sqlite_constraint(
            exc, sqlite3.SQLITE_CONSTRAINT_TRIGGER, "BOOKING_MASTER_INTERVAL_OVERLAP"
        )
        or matches_sqlite_constraint(
            exc, sqlite3.SQLITE_CONSTRAINT_TRIGGER, "BOOKING_BLOCKED_INTERVAL_OVERLAP"
        )
        or matches_sqlite_constraint(
            exc,
            sqlite3.SQLITE_CONSTRAINT_UNIQUE,
            "UNIQUE constraint failed: bookings.master_id, bookings.booking_date, bookings.start_time",
        )
    )


def translate_booking_integrity_error(
    exc: IntegrityError,
    *,
    start_time: Optional[time] = None,
    end_time: Optional[time] = None,
    master_name: Optional[str] = None,
    slot_conflict_message: Optional[str] = None,
) -> Optional[BookingConflictError]:
    """Translate known booking SQLite constraint failures into domain BookingConflictError."""
    if is_client_overlap_integrity_error(exc):
        if start_time is not None and end_time is not None:
            return BookingConflictError(
                f"У вас уже есть активная запись на {start_time.strftime('%H:%M')} — "
                f"{end_time.strftime('%H:%M')}"
            )
        return BookingConflictError("У вас уже есть активная запись на это время")

    if not is_active_slot_integrity_error(exc):
        return None

    if slot_conflict_message is not None:
        return BookingConflictError(slot_conflict_message)
    if master_name is not None and start_time is not None and end_time is not None:
        return BookingConflictError(
            f"Выбранное время ({start_time.strftime('%H:%M')} — {end_time.strftime('%H:%M')}) "
            f"уже занято другим клиентом у мастера {master_name}"
        )
    if start_time is not None and end_time is not None:
        return BookingConflictError(
            f"Выбранное время ({start_time.strftime('%H:%M')} — {end_time.strftime('%H:%M')}) "
            "уже занято у выбранного мастера"
        )
    if master_name is not None:
        return BookingConflictError(f"Мастер {master_name} уже занят в это время")
    return BookingConflictError("Выбранное время уже занято")
