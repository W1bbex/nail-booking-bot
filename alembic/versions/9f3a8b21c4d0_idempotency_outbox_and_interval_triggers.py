"""Add idempotency_records, notification_outbox, and SQLite interval overlap triggers.

Revision ID: 9f3a8b21c4d0
Revises: 2a7f9c1d4b80
Create Date:

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "9f3a8b21c4d0"
down_revision: Union[str, Sequence[str], None] = "2a7f9c1d4b80"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create idempotency_records, notification_outbox, and SQLite booking overlap guards."""
    op.create_table(
        "idempotency_records",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("scope", sa.String(length=64), nullable=False),
        sa.Column("actor_telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("booking_id", sa.Integer(), nullable=True),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "scope",
            "actor_telegram_id",
            "idempotency_key",
            name="uq_idempotency_scope_actor_key",
        ),
    )
    op.create_index(
        op.f("ix_idempotency_records_actor_telegram_id"),
        "idempotency_records",
        ["actor_telegram_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_idempotency_records_booking_id"),
        "idempotency_records",
        ["booking_id"],
        unique=False,
    )

    op.create_table(
        "notification_outbox",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("booking_id", sa.Integer(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_notification_outbox_event_type"),
        "notification_outbox",
        ["event_type"],
        unique=False,
    )
    op.create_index(
        op.f("ix_notification_outbox_booking_id"),
        "notification_outbox",
        ["booking_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_notification_outbox_status"),
        "notification_outbox",
        ["status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_notification_outbox_next_attempt_at"),
        "notification_outbox",
        ["next_attempt_at"],
        unique=False,
    )

    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute(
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
            """
        )
        op.execute(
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
            """
        )


def downgrade() -> None:
    """Drop SQLite overlap triggers, notification_outbox, and idempotency_records."""
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS trg_bookings_no_overlap_update")
        op.execute("DROP TRIGGER IF EXISTS trg_bookings_no_overlap_insert")

    op.drop_index(op.f("ix_notification_outbox_next_attempt_at"), table_name="notification_outbox")
    op.drop_index(op.f("ix_notification_outbox_status"), table_name="notification_outbox")
    op.drop_index(op.f("ix_notification_outbox_booking_id"), table_name="notification_outbox")
    op.drop_index(op.f("ix_notification_outbox_event_type"), table_name="notification_outbox")
    op.drop_table("notification_outbox")

    op.drop_index(op.f("ix_idempotency_records_booking_id"), table_name="idempotency_records")
    op.drop_index(op.f("ix_idempotency_records_actor_telegram_id"), table_name="idempotency_records")
    op.drop_table("idempotency_records")
