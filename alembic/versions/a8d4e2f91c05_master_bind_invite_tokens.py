"""Add bind_token_hash and bind_token_expires_at to masters for one-time invite links.

Revision ID: a8d4e2f91c05
Revises: f2c8d1e9a401
Create Date: 2026-12-17 03:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a8d4e2f91c05"
down_revision: Union[str, Sequence[str], None] = "f2c8d1e9a401"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add hashed single-use invite token fields on masters table."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    master_cols = {col["name"] for col in inspector.get_columns("masters")}
    if "bind_token_hash" not in master_cols:
        op.add_column("masters", sa.Column("bind_token_hash", sa.String(length=64), nullable=True))
    if "bind_token_expires_at" not in master_cols:
        op.add_column("masters", sa.Column("bind_token_expires_at", sa.DateTime(), nullable=True))

    master_indexes = {idx["name"] for idx in inspector.get_indexes("masters")}
    if "ix_masters_bind_token_hash" not in master_indexes:
        op.create_index("ix_masters_bind_token_hash", "masters", ["bind_token_hash"], unique=False)


def downgrade() -> None:
    """Drop invite token index and columns cleanly without altering SQLite triggers."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    master_indexes = {idx["name"] for idx in inspector.get_indexes("masters")}
    if "ix_masters_bind_token_hash" in master_indexes:
        op.drop_index("ix_masters_bind_token_hash", table_name="masters")

    master_cols = {col["name"] for col in inspector.get_columns("masters")}
    if "bind_token_expires_at" in master_cols:
        op.drop_column("masters", "bind_token_expires_at")
    if "bind_token_hash" in master_cols:
        op.drop_column("masters", "bind_token_hash")
