"""Add mutation_token to blocked_intervals and deadline_tz to bookings.

Revision ID: f2c8d1e9a401
Revises: e1b9c3f4a712
Create Date: 2026-12-14 20:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f2c8d1e9a401"
down_revision: Union[str, Sequence[str], None] = "e1b9c3f4a712"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add per-instance mutation_token on blocked_intervals and deadline_tz on bookings."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    blocked_cols = {col["name"] for col in inspector.get_columns("blocked_intervals")}
    if "mutation_token" not in blocked_cols:
        op.add_column("blocked_intervals", sa.Column("mutation_token", sa.String(length=32), nullable=True))

    booking_cols = {col["name"] for col in inspector.get_columns("bookings")}
    if "deadline_tz" not in booking_cols:
        op.add_column("bookings", sa.Column("deadline_tz", sa.String(length=64), nullable=True))


def downgrade() -> None:
    """Remove mutation_token and deadline_tz columns without dropping tables referenced by SQLite triggers."""
    op.drop_column("bookings", "deadline_tz")
    op.drop_column("blocked_intervals", "mutation_token")
