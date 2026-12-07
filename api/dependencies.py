"""
Shared FastAPI dependencies.
Provides Dependency Injection for Aiogram Bot instance, database sessions, and current users.
"""
from typing import Optional

from aiogram import Bot
from fastapi import Request


def get_bot(request: Request) -> Optional[Bot]:
    """Retrieve the active Aiogram Bot instance via Dependency Injection from app.state."""
    return getattr(request.app.state, "bot", None)
