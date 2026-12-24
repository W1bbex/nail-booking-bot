from __future__ import annotations

import hashlib
import math
import uuid
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import (
    DDL,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Time,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def to_money(value: Decimal | float | int | str | None) -> Decimal:
    """Convert a numeric or string monetary amount into a 2-decimal Decimal."""
    if value is None:
        return Decimal("0.00")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Сумма должна быть конечным числом")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Некорректное числовое значение суммы") from exc
    if not dec.is_finite():
        raise ValueError("Сумма должна быть конечным числом")
    try:
        return dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError("Сумма слишком велика или некорректна") from exc


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_now_naive() -> datetime:
    """Return current UTC timestamp as a naive datetime matching SQLite DateTime columns."""
    return datetime.now(UTC).replace(tzinfo=None)


def build_booking_version_token(booking: Any) -> str:
    """Return a compact 10-hex-char fingerprint tying user/master confirmations to the current slot state."""
    booking_date = getattr(booking, "booking_date", None)
    start_time = getattr(booking, "start_time", None)
    end_time = getattr(booking, "end_time", None)
    date_part = booking_date.isoformat() if isinstance(booking_date, date) else str(booking_date or "")
    start_part = start_time.strftime("%H:%M") if isinstance(start_time, time) else str(start_time or "")
    end_part = end_time.strftime("%H:%M") if isinstance(end_time, time) else str(end_time or "")
    raw = (
        f"{getattr(booking, 'id', 0)}|"
        f"{getattr(booking, 'master_id', 0) or 0}|"
        f"{getattr(booking, 'service_id', 0) or 0}|"
        f"{date_part}|{start_part}|{end_part}|"
        f"{getattr(booking, 'status', '') or ''}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]


def build_block_fingerprint(interval: Any) -> str:
    """Return a compact 12-hex-char fingerprint tying an unblock action to a specific break instance."""
    token_part = getattr(interval, "mutation_token", None) or getattr(interval, "reason", None) or ""
    raw = (
        f"{getattr(interval, 'master_id', 0)}|"
        f"{interval.booking_date.isoformat()}|"
        f"{interval.start_time.strftime('%H:%M')}|"
        f"{interval.end_time.strftime('%H:%M')}|"
        f"{token_part}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


ACTIVE_BOOKING_STATUSES: tuple[str, ...] = (
    "pending",
    "confirmed",
    "awaiting_client_choice",
)


def get_booking_duration_minutes(booking: Any) -> int:
    """Return visit duration in minutes from saved [start_time, end_time), with service fallback."""
    start_t = getattr(booking, "start_time", None)
    end_t = getattr(booking, "end_time", None)
    if isinstance(start_t, time) and isinstance(end_t, time):
        diff = (end_t.hour * 60 + end_t.minute) - (start_t.hour * 60 + start_t.minute)
        if diff > 0:
            return diff
    service = getattr(booking, "service", None)
    if service is not None and getattr(service, "duration_minutes", None) is not None:
        return int(service.duration_minutes)
    return 60


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(160), default="")
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    role: Mapped[str] = mapped_column(String(32), default="client")  # client, admin, master
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

    bookings: Mapped[list[Booking]] = relationship("Booking", back_populates="client_user")


class Master(Base):
    __tablename__ = "masters"
    __table_args__ = (
        Index(
            "uq_masters_active_telegram_id",
            "telegram_id",
            unique=True,
            sqlite_where=text("telegram_id IS NOT NULL AND archived_at IS NULL"),
            postgresql_where=text("telegram_id IS NOT NULL AND archived_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    full_name: Mapped[str] = mapped_column(String(120))
    specialization: Mapped[str] = mapped_column(String(200), default="")
    experience_years: Mapped[int] = mapped_column(Integer, default=3)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    telegram_username: Mapped[str | None] = mapped_column(String(80), nullable=True, default=None)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True, default=None)
    bind_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True, default=None)
    bind_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)

    bookings: Mapped[list[Booking]] = relationship("Booking", back_populates="master")
    blocked_intervals: Mapped[list[BlockedInterval]] = relationship("BlockedInterval", back_populates="master")


class Service(Base):
    __tablename__ = "services"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(String(80), default="Маникюр")
    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_minutes: Mapped[int] = mapped_column(Integer, default=60)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)

    bookings: Mapped[list[Booking]] = relationship("Booking", back_populates="service")


class Booking(Base):
    __tablename__ = "bookings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    master_id: Mapped[int] = mapped_column(ForeignKey("masters.id"), index=True)
    service_id: Mapped[int] = mapped_column(ForeignKey("services.id"), index=True)

    booking_date: Mapped[date] = mapped_column(Date, index=True)
    start_time: Mapped[time] = mapped_column(Time, index=True)
    end_time: Mapped[time] = mapped_column(Time, index=True)

    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"))

    status: Mapped[str] = mapped_column(
        String(32), default="pending", index=True
    )  # pending, confirmed, cancelled_by_client, cancelled_by_admin, completed, awaiting_client_choice

    is_any_master: Mapped[bool] = mapped_column(Boolean, default=False)
    declined_master_ids: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    assignment_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    client_reassign_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    deadline_tz: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)

    client_name: Mapped[str] = mapped_column(String(160), default="")
    client_phone: Mapped[str] = mapped_column(String(40), default="")
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    client_user: Mapped[User] = relationship("User", back_populates="bookings")
    master: Mapped[Master] = relationship("Master", back_populates="bookings")
    service: Mapped[Service] = relationship("Service", back_populates="bookings")

    __table_args__ = (
        Index(
            "idx_unique_active_master_slot",
            "master_id",
            "booking_date",
            "start_time",
            unique=True,
            sqlite_where=text("status IN ('pending', 'confirmed', 'awaiting_client_choice')"),
            postgresql_where=text("status IN ('pending', 'confirmed', 'awaiting_client_choice')"),
        ),
    )


class BlockedInterval(Base):
    __tablename__ = "blocked_intervals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    master_id: Mapped[int] = mapped_column(ForeignKey("masters.id"), index=True)
    booking_date: Mapped[date] = mapped_column(Date, index=True)
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time] = mapped_column(Time)
    reason: Mapped[str | None] = mapped_column(String(160), nullable=True)
    mutation_token: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
        default=lambda: uuid.uuid4().hex[:12],
    )

    master: Mapped[Master] = relationship("Master", back_populates="blocked_intervals")


class BookingMessage(Base):
    __tablename__ = "booking_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id"), index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    message_id: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(32), default="admin_card")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(64))
    actor_telegram_id: Mapped[int] = mapped_column(BigInteger, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_hash: Mapped[str] = mapped_column(String(64))
    booking_id: Mapped[int | None] = mapped_column(
        ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True, index=True
    )
    response_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

    __table_args__ = (
        UniqueConstraint(
            "scope",
            "actor_telegram_id",
            "idempotency_key",
            name="uq_idempotency_scope_actor_key",
        ),
    )


class NotificationOutbox(Base):
    __tablename__ = "notification_outbox"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    booking_id: Mapped[int] = mapped_column(
        ForeignKey("bookings.id", ondelete="CASCADE"), index=True
    )
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


SQLITE_BOOKING_OVERLAP_TRIGGERS = (
    """
    CREATE TRIGGER IF NOT EXISTS trg_bookings_no_overlap_insert
    BEFORE INSERT ON bookings
    WHEN NEW.status IN ('pending', 'confirmed', 'awaiting_client_choice')
    BEGIN
        SELECT RAISE(ABORT, 'BOOKING_MASTER_INTERVAL_OVERLAP')
        WHERE EXISTS (
            SELECT 1 FROM bookings
            WHERE master_id = NEW.master_id
              AND booking_date = NEW.booking_date
              AND status IN ('pending', 'confirmed', 'awaiting_client_choice')
              AND start_time < NEW.end_time
              AND end_time > NEW.start_time
        );
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_bookings_no_overlap_update
    BEFORE UPDATE OF master_id, booking_date, start_time, end_time, status ON bookings
    WHEN NEW.status IN ('pending', 'confirmed', 'awaiting_client_choice')
    BEGIN
        SELECT RAISE(ABORT, 'BOOKING_MASTER_INTERVAL_OVERLAP')
        WHERE EXISTS (
            SELECT 1 FROM bookings
            WHERE master_id = NEW.master_id
              AND booking_date = NEW.booking_date
              AND id != NEW.id
              AND status IN ('pending', 'confirmed', 'awaiting_client_choice')
              AND start_time < NEW.end_time
              AND end_time > NEW.start_time
        );
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_bookings_no_client_overlap_insert
    BEFORE INSERT ON bookings
    WHEN NEW.status IN ('pending', 'confirmed', 'awaiting_client_choice')
    BEGIN
        SELECT RAISE(ABORT, 'BOOKING_CLIENT_INTERVAL_OVERLAP')
        WHERE EXISTS (
            SELECT 1 FROM bookings
            WHERE client_user_id = NEW.client_user_id
              AND master_id != NEW.master_id
              AND booking_date = NEW.booking_date
              AND status IN ('pending', 'confirmed', 'awaiting_client_choice')
              AND start_time < NEW.end_time
              AND end_time > NEW.start_time
        );
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_bookings_no_client_overlap_update
    BEFORE UPDATE OF client_user_id, master_id, booking_date, start_time, end_time, status ON bookings
    WHEN NEW.status IN ('pending', 'confirmed', 'awaiting_client_choice')
    BEGIN
        SELECT RAISE(ABORT, 'BOOKING_CLIENT_INTERVAL_OVERLAP')
        WHERE EXISTS (
            SELECT 1 FROM bookings
            WHERE client_user_id = NEW.client_user_id
              AND master_id != NEW.master_id
              AND booking_date = NEW.booking_date
              AND id != NEW.id
              AND status IN ('pending', 'confirmed', 'awaiting_client_choice')
              AND start_time < NEW.end_time
              AND end_time > NEW.start_time
        );
    END;
    """,
)

for _idx, _ddl_sql in enumerate(SQLITE_BOOKING_OVERLAP_TRIGGERS):
    event.listen(
        Booking.__table__,
        "after_create",
        DDL(_ddl_sql).execute_if(dialect="sqlite"),  # type: ignore[no-untyped-call]
    )


SQLITE_CROSS_TABLE_OVERLAP_TRIGGERS = (
    """
    CREATE TRIGGER IF NOT EXISTS trg_bookings_no_blocked_overlap_insert
    BEFORE INSERT ON bookings
    WHEN NEW.status IN ('pending', 'confirmed', 'awaiting_client_choice')
    BEGIN
        SELECT RAISE(ABORT, 'BOOKING_BLOCKED_INTERVAL_OVERLAP')
        WHERE EXISTS (
            SELECT 1 FROM blocked_intervals
            WHERE master_id = NEW.master_id
              AND booking_date = NEW.booking_date
              AND start_time < NEW.end_time
              AND end_time > NEW.start_time
        );
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_bookings_no_blocked_overlap_update
    BEFORE UPDATE OF master_id, booking_date, start_time, end_time, status ON bookings
    WHEN NEW.status IN ('pending', 'confirmed', 'awaiting_client_choice')
    BEGIN
        SELECT RAISE(ABORT, 'BOOKING_BLOCKED_INTERVAL_OVERLAP')
        WHERE EXISTS (
            SELECT 1 FROM blocked_intervals
            WHERE master_id = NEW.master_id
              AND booking_date = NEW.booking_date
              AND start_time < NEW.end_time
              AND end_time > NEW.start_time
        );
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_blocked_no_booking_overlap_insert
    BEFORE INSERT ON blocked_intervals
    BEGIN
        SELECT RAISE(ABORT, 'BLOCKED_INTERVAL_BOOKING_OVERLAP')
        WHERE EXISTS (
            SELECT 1 FROM bookings
            WHERE master_id = NEW.master_id
              AND booking_date = NEW.booking_date
              AND status IN ('pending', 'confirmed', 'awaiting_client_choice')
              AND start_time < NEW.end_time
              AND end_time > NEW.start_time
        );
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_blocked_no_booking_overlap_update
    BEFORE UPDATE OF master_id, booking_date, start_time, end_time ON blocked_intervals
    BEGIN
        SELECT RAISE(ABORT, 'BLOCKED_INTERVAL_BOOKING_OVERLAP')
        WHERE EXISTS (
            SELECT 1 FROM bookings
            WHERE master_id = NEW.master_id
              AND booking_date = NEW.booking_date
              AND status IN ('pending', 'confirmed', 'awaiting_client_choice')
              AND start_time < NEW.end_time
              AND end_time > NEW.start_time
        );
    END;
    """,
)

for _ddl_sql in SQLITE_CROSS_TABLE_OVERLAP_TRIGGERS:
    event.listen(
        Base.metadata,
        "after_create",
        DDL(_ddl_sql).execute_if(dialect="sqlite"),  # type: ignore[no-untyped-call]
    )


