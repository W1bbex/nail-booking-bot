from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import core.config as core_config
from core.logger import setup_logger

logger = setup_logger("backup")

DEFAULT_MAX_BACKUPS = 7
BACKUP_DIR = core_config.DATA_DIR / "backups"
# Shared lock so graceful shutdown waits for an in-flight backup worker thread before close_db()
BACKUP_IO_LOCK = threading.Lock()


def _default_db_path() -> Path:
    return Path(core_config.settings.db_path) if core_config.settings._loaded else core_config.DB_PATH


def _default_backup_dir() -> Path:
    if core_config.is_local_preview_enabled():
        return core_config.DATA_DIR / "preview_backups"
    return core_config.DATA_DIR / "backups"


def cleanup_old_backups(backup_dir: Path | str, max_backups: int = DEFAULT_MAX_BACKUPS) -> list[Path]:
    """
    Scans backup_dir for studio_*.db files and removes the oldest ones
    if the total count exceeds max_backups. Prevents unbounded storage growth (nested backups).
    """
    if max_backups < 1:
        raise ValueError("max_backups должен быть не меньше 1")
    backup_path = Path(backup_dir)
    if not backup_path.exists():
        return []

    # Only match single-level flat backup files with resilient stat()
    backup_entries: list[tuple[Path, float]] = []
    for p in backup_path.glob("studio_*.db"):
        try:
            if not p.is_file():
                continue
            backup_entries.append((p, p.stat().st_mtime))
        except OSError:
            continue
    # Sort descending: newest first
    backup_entries.sort(key=lambda item: item[1], reverse=True)
    backups = [item[0] for item in backup_entries]

    removed: list[Path] = []
    if len(backups) > max_backups:
        for old in backups[max_backups:]:
            try:
                old.unlink()
                removed.append(old)
                logger.info(f"Rotated old database backup: {old.name}")
            except OSError as e:
                logger.warning(f"Could not remove old backup {old.name}: {e}")

    return removed


def backup_sqlite_database(
    db_path: Path | str | None = None,
    backup_dir: Path | str | None = None,
    max_backups: int = DEFAULT_MAX_BACKUPS,
) -> Path | None:
    """
    Creates a consistent SQLite online snapshot using sqlite3.Connection.backup()
    without blocking WAL writers or risking page corruption.
    Enforces strict retention limit (max_backups).
    """
    src_file = Path(db_path) if db_path else _default_db_path()
    dest_dir = Path(backup_dir) if backup_dir else _default_backup_dir()

    if not src_file.is_file() or src_file.stat().st_size == 0:
        logger.debug(f"Source database does not exist or is empty: {src_file}")
        return None

    tmp_path: Path | None = None
    with BACKUP_IO_LOCK:
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            dest_file = dest_dir / f"studio_{timestamp}_{uuid.uuid4().hex[:6]}.db"

            fd, tmp_name = tempfile.mkstemp(dir=dest_dir, prefix=".studio_", suffix=".tmp")
            os.close(fd)
            tmp_path = Path(tmp_name)

            # sqlite3 native online backup into unique temp file, verify integrity, then atomic replace
            src_conn = sqlite3.connect(f"{src_file.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0)
            try:
                dst_conn = sqlite3.connect(str(tmp_path), timeout=30.0)
                try:
                    src_conn.backup(dst_conn)
                    quick_row = dst_conn.execute("PRAGMA quick_check(1)").fetchone()
                    if not quick_row or str(quick_row[0]).strip().lower() != "ok":
                        raise sqlite3.DatabaseError(f"Backup failed PRAGMA quick_check: {quick_row}")
                finally:
                    dst_conn.close()
            finally:
                src_conn.close()

            os.replace(tmp_path, dest_file)
            logger.info(
                f"Database backup created: {dest_file.name} "
                f"({dest_file.stat().st_size / 1024:.1f} KB)"
            )
        except Exception as e:
            logger.error(f"Failed to create database backup: {e}", exc_info=True)
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            return None

        try:
            cleanup_old_backups(dest_dir, max_backups=max_backups)
        except Exception as rot_err:
            logger.warning(f"Database backup {dest_file.name} saved, but rotation failed: {rot_err}")
        return dest_file


def get_backup_stats(backup_dir: Path | str | None = None) -> dict[str, Any]:
    """
    Returns summary info about stored backups.
    """
    dest_dir = Path(backup_dir) if backup_dir else _default_backup_dir()
    if not dest_dir.exists():
        return {"count": 0, "total_kb": 0.0, "latest": None, "backups": []}

    stat_entries: list[tuple[Path, float, int]] = []
    for p in dest_dir.glob("studio_*.db"):
        try:
            if not p.is_file():
                continue
            st = p.stat()
            stat_entries.append((p, st.st_mtime, st.st_size))
        except OSError:
            continue
    stat_entries.sort(key=lambda item: item[1], reverse=True)

    items = []
    total_bytes = 0
    for b, mtime_ts, sz in stat_entries:
        total_bytes += sz
        mtime = datetime.fromtimestamp(mtime_ts)
        items.append({
            "name": b.name,
            "size_kb": round(sz / 1024, 1),
            "created_at": mtime.strftime("%d.%m.%Y %H:%M:%S"),
        })

    return {
        "count": len(items),
        "total_kb": round(total_bytes / 1024, 1),
        "latest": items[0] if items else None,
        "backups": items,
    }


async def database_backup_loop(
    stop_event: asyncio.Event,
    interval_hours: int = 24,
    max_backups: int = DEFAULT_MAX_BACKUPS,
) -> None:
    """
    Background worker: executes periodic database backups every interval_hours.
    """
    logger.info(f"Starting database backup background task (interval={interval_hours}h, max={max_backups})...")

    # Initial safety backup on startup (delayed 5s to allow DB init to complete)
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=5.0)
    except TimeoutError:
        pass

    if not stop_event.is_set():
        try:
            await asyncio.to_thread(backup_sqlite_database, max_backups=max_backups)
        except Exception:
            logger.exception("Unexpected error during initial database backup")

    interval_seconds = interval_hours * 3600
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except TimeoutError:
            if not stop_event.is_set():
                try:
                    await asyncio.to_thread(backup_sqlite_database, max_backups=max_backups)
                except Exception:
                    logger.exception("Unexpected error during periodic database backup")
