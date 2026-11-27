"""Convert prices to Numeric(10, 2) and expand declined_master_ids to Text.

Revision ID: 2a7f9c1d4b80
Revises: 98ce06d83553
Create Date:

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "2a7f9c1d4b80"
down_revision: Union[str, Sequence[str], None] = "98ce06d83553"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade monetary columns to Numeric(10, 2) and expand declined_master_ids to Text."""
    with op.batch_alter_table("services", schema=None) as batch_op:
        batch_op.alter_column(
            "price",
            existing_type=sa.Float(),
            type_=sa.Numeric(precision=10, scale=2),
            existing_nullable=False,
        )

    with op.batch_alter_table("bookings", schema=None) as batch_op:
        batch_op.alter_column(
            "price",
            existing_type=sa.Float(),
            type_=sa.Numeric(precision=10, scale=2),
            existing_nullable=False,
        )
        batch_op.alter_column(
            "declined_master_ids",
            existing_type=sa.String(length=255),
            type_=sa.Text(),
            existing_nullable=True,
        )


def downgrade() -> None:
    """Revert monetary columns to Float and declined_master_ids to String(255)."""
    with op.batch_alter_table("bookings", schema=None) as batch_op:
        batch_op.alter_column(
            "declined_master_ids",
            existing_type=sa.Text(),
            type_=sa.String(length=255),
            existing_nullable=True,
        )
        batch_op.alter_column(
            "price",
            existing_type=sa.Numeric(precision=10, scale=2),
            type_=sa.Float(),
            existing_nullable=False,
        )

    with op.batch_alter_table("services", schema=None) as batch_op:
        batch_op.alter_column(
            "price",
            existing_type=sa.Numeric(precision=10, scale=2),
            type_=sa.Float(),
            existing_nullable=False,
        )
