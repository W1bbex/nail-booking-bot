"""Shared Pydantic request schemas for client and admin booking API routes."""

from datetime import date, time
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator

from core.validation import (
    normalize_optional_comment,
    parse_strict_date,
    parse_strict_time,
    validate_phone_input,
)


class BookingPayloadBase(BaseModel):
    """Shared booking input fields and validators for client and manual admin bookings."""

    master_id: int = Field(ge=0)
    service_id: int = Field(gt=0)
    date: date
    start_time: time
    client_name: str = Field(min_length=2, max_length=100)
    client_phone: str = Field(min_length=6, max_length=30)
    comment: Optional[str] = Field(default=None, max_length=500)

    @field_validator("date", mode="before")
    @classmethod
    def _validate_date(cls, v: Any) -> date:
        return parse_strict_date(v)

    @field_validator("start_time", mode="before")
    @classmethod
    def _validate_start_time(cls, v: Any) -> time:
        return parse_strict_time(v)

    @field_validator("client_name", mode="before")
    @classmethod
    def _validate_client_name(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("Имя клиента должно быть строкой")
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Имя клиента должно содержать минимум 2 символа")
        return cleaned

    @field_validator("client_phone", mode="before")
    @classmethod
    def _validate_client_phone(cls, v: Any) -> str:
        return validate_phone_input(v)

    @field_validator("comment", mode="before")
    @classmethod
    def _validate_comment(cls, v: Any) -> Optional[str]:
        return normalize_optional_comment(v, max_length=500)
