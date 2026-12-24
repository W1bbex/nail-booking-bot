"""
Shared FastAPI dependencies.
Provides Dependency Injection for Aiogram Bot instance, database sessions, and current users.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from aiogram import Bot
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.logger import setup_logger

logger = setup_logger("api.notifications")
POST_COMMIT_NOTIFICATION_TIMEOUT_SECONDS = 5.0


def get_bot(request: Request) -> Bot | None:
    """Retrieve the active Aiogram Bot instance via Dependency Injection from app.state."""
    return getattr(request.app.state, "bot", None)


async def run_post_commit_notification(
    db: AsyncSession,
    booking_id: int,
    label: str,
    deliver: Callable[[], Awaitable[None]],
    *,
    timeout_seconds: float = POST_COMMIT_NOTIFICATION_TIMEOUT_SECONDS,
) -> None:
    """Execute a bounded best-effort post-commit notification without failing committed HTTP responses."""
    try:
        await asyncio.wait_for(deliver(), timeout=timeout_seconds)
    except Exception:
        logger.exception(
            "Post-commit %s notification failed for booking #%s",
            label,
            booking_id,
        )
        if db.in_transaction():
            try:
                await db.rollback()
            except Exception:
                logger.exception(
                    "Post-commit rollback failed for booking #%s",
                    booking_id,
                )
