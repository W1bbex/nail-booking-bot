"""Add partial unique index for non-archived Master.telegram_id bindings.

Revision ID: d7f1a4e82c19
Revises: c4e2d9a71b03
Create Date:

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7f1a4e82c19"
down_revision: Union[str, Sequence[str], None] = "c4e2d9a71b03"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Deduplicate active Master.telegram_id rows and create partial unique index."""
    op.execute(
        """
        UPDATE masters
        SET telegram_id = NULL
        WHERE archived_at IS NULL
          AND telegram_id IS NOT NULL
          AND id NOT IN (
              SELECT MAX(id)
              FROM masters
              WHERE archived_at IS NULL AND telegram_id IS NOT NULL
              GROUP BY telegram_id
          )
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_masters_active_telegram_id
        ON masters (telegram_id)
        WHERE telegram_id IS NOT NULL AND archived_at IS NULL
        """
    )


def downgrade() -> None:
    """Drop partial unique index on Master.telegram_id."""
    op.execute("DROP INDEX IF EXISTS uq_masters_active_telegram_id")
