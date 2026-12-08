"""Add SQLite client interval overlap triggers across masters.

Revision ID: e1b9c3f4a712
Revises: d7f1a4e82c19
Create Date:

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e1b9c3f4a712"
down_revision: Union[str, Sequence[str], None] = "d7f1a4e82c19"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create SQLite triggers preventing overlapping active bookings for the same client."""
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute(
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
            """
        )
        op.execute(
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
            """
        )


def downgrade() -> None:
    """Drop SQLite client interval overlap triggers."""
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS trg_bookings_no_client_overlap_update")
        op.execute("DROP TRIGGER IF EXISTS trg_bookings_no_client_overlap_insert")
