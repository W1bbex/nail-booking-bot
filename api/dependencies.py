"""
Shared FastAPI dependencies.
Provides Dependency Injection for Aiogram Bot instance, database sessions, and current users.
"""

from __future__ import annotations

from aiogram import Bot
from fastapi import Request


def get_bot(request: Request) -> Bot | None:
    """Retrieve the active Aiogram Bot instance via Dependency Injection from app.state."""
    return getattr(request.app.state, "bot", None)
