"""Compatibility shim preserving the legacy booking_lock proxy over the exclusive transaction gate."""

from __future__ import annotations

from core.db_transactions import transaction_manager

booking_lock = transaction_manager.exclusive_lock_proxy()
