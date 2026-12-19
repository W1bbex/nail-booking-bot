"""
Analytics and financial statistics calculation service.
Pure domain logic: calculating daily/period revenue, occupancy, average check,
and booking status breakdown.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from core.models import Booking, to_money


def _booking_price_decimal(booking: Booking) -> Decimal:
    raw = booking.price if booking.price is not None else (booking.service.price if booking.service else Decimal("0.00"))
    return to_money(raw)


def calculate_schedule_stats(bookings: Sequence[Booking]) -> dict[str, Any]:
    """
    Computes revenue and status breakdown for a list of bookings.
    Uses snapshotted booking price when available, falling back to service catalog price.
    """
    revenue = sum(
        (_booking_price_decimal(b) for b in bookings if b.status in ("confirmed", "completed")),
        Decimal("0.00"),
    )
    expected_revenue = sum(
        (
            _booking_price_decimal(b)
            for b in bookings
            if b.status in ("confirmed", "completed", "pending", "awaiting_client_choice")
        ),
        Decimal("0.00"),
    )
    total_count = len(bookings)
    pending_count = sum(1 for b in bookings if b.status == "pending")
    confirmed_count = sum(1 for b in bookings if b.status == "confirmed")
    completed_count = sum(1 for b in bookings if b.status == "completed")
    awaiting_choice_count = sum(1 for b in bookings if b.status == "awaiting_client_choice")
    cancelled_count = sum(1 for b in bookings if b.status.startswith("cancelled"))
    avg_check = (
        int(round(revenue / (completed_count + confirmed_count), 0))
        if (completed_count + confirmed_count) > 0
        else 0
    )

    return {
        "revenue": float(revenue),
        "expected_revenue": float(expected_revenue),
        "total": total_count,
        "pending": pending_count,
        "confirmed": confirmed_count,
        "completed": completed_count,
        "awaiting_client_choice": awaiting_choice_count,
        "cancelled": cancelled_count,
        "avg_check": avg_check,
    }
