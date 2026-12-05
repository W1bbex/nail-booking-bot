"""Add SQLite cross-table overlap triggers between bookings and blocked_intervals.

Revision ID: c4e2d9a71b03
Revises: 9f3a8b21c4d0
Create Date:

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4e2d9a71b03"
down_revision: Union[str, Sequence[str], None] = "9f3a8b21c4d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create SQLite triggers preventing overlap between active bookings and blocked intervals."""
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute(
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
            """
        )
        op.execute(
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
            """
        )
        op.execute(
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
            """
        )
        op.execute(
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
            """
        )


def downgrade() -> None:
    """Drop SQLite cross-table interval overlap triggers."""
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS trg_blocked_no_booking_overlap_update")
        op.execute("DROP TRIGGER IF EXISTS trg_blocked_no_booking_overlap_insert")
        op.execute("DROP TRIGGER IF EXISTS trg_bookings_no_blocked_overlap_update")
        op.execute("DROP TRIGGER IF EXISTS trg_bookings_no_blocked_overlap_insert")
