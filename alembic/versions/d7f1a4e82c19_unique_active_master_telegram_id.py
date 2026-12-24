"""Add partial unique index for non-archived Master.telegram_id bindings.

Revision ID: d7f1a4e82c19
Revises: c4e2d9a71b03
Create Date:

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7f1a4e82c19"
down_revision: Union[str, Sequence[str], None] = "c4e2d9a71b03"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Safely deduplicate non-archived Master.telegram_id bindings, preferring active masters."""
    import logging

    logger = logging.getLogger("alembic.runtime.migration")
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            """
            SELECT id, full_name, telegram_id, is_active
            FROM masters
            WHERE archived_at IS NULL AND telegram_id IS NOT NULL
            ORDER BY telegram_id ASC, is_active DESC, id DESC
            """
        )
    ).fetchall()

    grouped: dict[int, list[tuple[int, str, bool]]] = {}
    for row_id, full_name, tg_id, is_active in rows:
        grouped.setdefault(int(tg_id), []).append((int(row_id), str(full_name or ""), bool(is_active)))

    to_clear: list[tuple[int, int]] = []
    for tg_id, members in grouped.items():
        if len(members) <= 1:
            continue
        active_members = [m for m in members if m[2]]
        kept = members[0]
        if len(active_members) > 1:
            desc = ", ".join(f"#{m[0]} ({m[1]})" for m in active_members)
            logger.warning(
                "Duplicate telegram_id=%s among active masters (%s); keeping #%s (%s) and recording cleared rows.",
                tg_id,
                desc,
                kept[0],
                kept[1],
            )
        else:
            desc = ", ".join(f"#{m[0]} ({m[1]}, active={m[2]})" for m in members[1:])
            logger.warning(
                "Deduplicating telegram_id=%s: keeping #%s (%s, active=%s), clearing %s.",
                tg_id,
                kept[0],
                kept[1],
                kept[2],
                desc,
            )
        for master_id, _name, _active in members[1:]:
            to_clear.append((master_id, tg_id))

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS _alembic_d7f1a4e82c19_cleared_master_tg (
            master_id INTEGER PRIMARY KEY,
            telegram_id INTEGER NOT NULL
        )
        """
    )
    for master_id, tg_id in to_clear:
        if conn.dialect.name == "sqlite":
            conn.execute(
                sa.text(
                    """
                    INSERT OR REPLACE INTO _alembic_d7f1a4e82c19_cleared_master_tg (master_id, telegram_id)
                    VALUES (:master_id, :telegram_id)
                    """
                ),
                {"master_id": master_id, "telegram_id": tg_id},
            )
        else:
            updated = conn.execute(
                sa.text(
                    """
                    UPDATE _alembic_d7f1a4e82c19_cleared_master_tg
                    SET telegram_id = :telegram_id
                    WHERE master_id = :master_id
                    """
                ),
                {"master_id": master_id, "telegram_id": tg_id},
            )
            if updated.rowcount == 0:
                conn.execute(
                    sa.text(
                        """
                        INSERT INTO _alembic_d7f1a4e82c19_cleared_master_tg (master_id, telegram_id)
                        VALUES (:master_id, :telegram_id)
                        """
                    ),
                    {"master_id": master_id, "telegram_id": tg_id},
                )
        conn.execute(
            sa.text("UPDATE masters SET telegram_id = NULL WHERE id = :master_id"),
            {"master_id": master_id},
        )

    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_masters_active_telegram_id
        ON masters (telegram_id)
        WHERE telegram_id IS NOT NULL AND archived_at IS NULL
        """
    )


def downgrade() -> None:
    """Drop partial unique index and restore any cleared Master.telegram_id bindings."""
    op.execute("DROP INDEX IF EXISTS uq_masters_active_telegram_id")
    conn = op.get_bind()
    table_exists = sa.inspect(conn).has_table("_alembic_d7f1a4e82c19_cleared_master_tg")
    if table_exists:
        saved_rows = conn.execute(
            sa.text("SELECT master_id, telegram_id FROM _alembic_d7f1a4e82c19_cleared_master_tg")
        ).fetchall()
        for master_id, tg_id in saved_rows:
            conn.execute(
                sa.text(
                    "UPDATE masters SET telegram_id = :tg_id WHERE id = :master_id AND telegram_id IS NULL"
                ),
                {"master_id": master_id, "tg_id": tg_id},
            )
        op.execute("DROP TABLE IF EXISTS _alembic_d7f1a4e82c19_cleared_master_tg")
