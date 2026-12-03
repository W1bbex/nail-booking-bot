import sqlite3

from sqlalchemy.exc import IntegrityError


def matches_sqlite_constraint(error: IntegrityError, code: int, detail: str) -> bool:
    """Match the driver error without reading the SQL statement or its parameters."""
    original = error.orig
    return (
        isinstance(original, sqlite3.IntegrityError)
        and getattr(original, "sqlite_errorcode", None) == code
        and str(original) == detail
    )
