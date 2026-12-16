"""Shared Pydantic request and response schemas for client and admin API routes."""

import datetime as dt
from typing import Any, Dict, List, Optional, Union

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
    date: dt.date
    start_time: dt.time
    client_name: str = Field(min_length=2, max_length=100)
    client_phone: str = Field(min_length=6, max_length=30)
    comment: Optional[str] = Field(default=None, max_length=500)

    @field_validator("date", mode="before")
    @classmethod
    def _validate_date(cls, v: Any) -> dt.date:
        return parse_strict_date(v)

    @field_validator("start_time", mode="before")
    @classmethod
    def _validate_start_time(cls, v: Any) -> dt.time:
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


class BookingCreateRequest(BookingPayloadBase):
    expected_price: Optional[float] = Field(default=None, ge=0.0, allow_inf_nan=False)
    expected_duration_minutes: Optional[int] = Field(default=None, ge=15, le=360)


class AdminManualBookingRequest(BookingPayloadBase):
    comment: Optional[str] = Field(default="Создано администратором через Mini App", max_length=500)
    expected_price: Optional[float] = Field(default=None, ge=0.0, allow_inf_nan=False)
    expected_duration_minutes: Optional[int] = Field(default=None, ge=15, le=360)


class BlockIntervalRequest(BaseModel):
    master_id: int
    date: str  # YYYY-MM-DD
    start_time: str  # HH:MM
    end_time: str  # HH:MM
    reason: Optional[str] = "Технический перерыв"


class ServiceCreateRequest(BaseModel):
    category: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=160)
    description: Optional[str] = None
    duration_minutes: int = Field(default=60, ge=15, le=360)
    price: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    is_active: bool = True


class ServiceUpdateRequest(BaseModel):
    category: Optional[str] = Field(None, max_length=80)
    name: Optional[str] = Field(None, max_length=160)
    description: Optional[str] = None
    duration_minutes: Optional[int] = Field(None, ge=15, le=360)
    price: Optional[float] = Field(None, ge=0.0, allow_inf_nan=False)
    is_active: Optional[bool] = None


class UpdatePriceRequest(BaseModel):
    price: float = Field(..., gt=0, allow_inf_nan=False)


class MasterCreateRequest(BaseModel):
    full_name: str = Field(min_length=1, max_length=120)
    specialization: str = Field(default="", max_length=200)
    experience_years: int = Field(default=3, ge=0, le=50)
    is_active: bool = True
    telegram_username: Optional[str] = Field(None, max_length=80)
    telegram_id: Optional[int] = Field(None, gt=0)


class MasterUpdateRequest(BaseModel):
    full_name: Optional[str] = Field(None, max_length=120)
    specialization: Optional[str] = Field(None, max_length=200)
    experience_years: Optional[int] = Field(None, ge=0, le=50)
    is_active: Optional[bool] = None
    telegram_username: Optional[str] = Field(None, max_length=80)
    telegram_id: Optional[int] = Field(None, gt=0)


class ToggleActiveRequest(BaseModel):
    is_active: Optional[bool] = None


class SalonSettingsUpdateRequest(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    tagline: Optional[str] = Field(None, max_length=200)
    address: Optional[str] = Field(None, min_length=1, max_length=240)
    phone: Optional[str] = Field(None, min_length=1, max_length=60)
    working_hours: Optional[str] = Field(None, min_length=1, max_length=120)
    description: Optional[str] = Field(None, max_length=2000)
    contact_telegram: Optional[str] = Field(None, max_length=120)
    landmark: Optional[str] = Field(None, max_length=240)
    socials: Optional[str] = Field(None, max_length=300)
    timezone: Optional[str] = Field(None, min_length=1, max_length=80)
    timeout_today_minutes: Optional[int] = Field(None, ge=1, le=1440)
    timeout_future_minutes: Optional[int] = Field(None, ge=1, le=1440)
    auto_assign_on_timeout: Optional[bool] = None
    work_start_hour: Optional[int] = Field(None, ge=0, le=23)
    work_end_hour: Optional[int] = Field(None, ge=1, le=23)
    expected_version: Optional[str] = Field(None, max_length=64)

    @field_validator("name", "address", "phone", "working_hours", "timezone", mode="before")
    @classmethod
    def _strip_required_non_empty(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("Значение должно быть строкой")
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Поле не может быть пустым")
        return cleaned


# --- Response schemas ---


class HealthCheckResponse(BaseModel):
    status: str
    service: str
    dev_mode: bool
    database: str
    telegram: str = "ok"


class ServerPublicInfo(BaseModel):
    dev_mode: bool
    public_url: str


class SalonInfoResponse(BaseModel):
    salon: Dict[str, Any]
    booking_rules: Dict[str, Any]
    server: ServerPublicInfo


class CurrentUserResponse(BaseModel):
    telegram_id: int
    full_name: str
    phone: Optional[str]
    role: str
    is_admin: bool
    is_master: bool
    master_id: Optional[int]


class ClientServiceItem(BaseModel):
    id: int
    category: str
    name: str
    description: Optional[str]
    duration_minutes: int
    price: float


class ClientMasterItem(BaseModel):
    id: int
    full_name: str
    specialization: str
    experience_years: int


class MasterSlotItem(BaseModel):
    start_time: str
    end_time: str
    duration_minutes: int
    available: bool
    reason: Optional[str]


class AnyMasterSlotItem(MasterSlotItem):
    master_id: int
    master_name: str


SlotItemResponse = Union[AnyMasterSlotItem, MasterSlotItem]


class BookingMasterRef(BaseModel):
    id: int
    full_name: str


class BookingCreateResponse(BaseModel):
    success: bool
    booking_id: int
    status: str
    master: Optional[BookingMasterRef]
    message: str


class ClientBookingItem(BaseModel):
    id: int
    date: str
    start_time: str
    end_time: str
    status: str
    service_id: int
    service_name: str
    service_duration: int
    service_price: float
    master_id: Optional[int] = None
    master_name: str
    comment: Optional[str]
    can_cancel: bool = True
    cancel_disabled_reason: Optional[str] = None


class BookingActionMessageResponse(BaseModel):
    success: bool
    booking_id: int
    status: str
    message: str


class BookingStatusActionResponse(BaseModel):
    success: bool
    booking_id: int
    status: str


class ScheduleStatsResponse(BaseModel):
    revenue: float
    expected_revenue: float
    total: int
    pending: int
    confirmed: int
    completed: int
    awaiting_client_choice: int
    cancelled: int
    avg_check: int


class AdminScheduleBookingItem(BaseModel):
    id: int
    start_time: str
    end_time: str
    status: str
    client_name: str
    client_phone: str
    client_telegram_id: Optional[int]
    service_name: str
    service_price: float
    master_id: int
    master_name: str
    comment: Optional[str]


class AdminBlockedIntervalItem(BaseModel):
    id: int
    master_id: int
    master_name: str
    start_time: str
    end_time: str
    reason: Optional[str]
    token: Optional[str] = None


class AdminScheduleResponse(BaseModel):
    date: str
    stats: ScheduleStatsResponse
    bookings: List[AdminScheduleBookingItem]
    blocked_intervals: List[AdminBlockedIntervalItem]


class AdminBookingListItem(BaseModel):
    id: int
    date: str
    start_time: str
    end_time: str
    status: str
    client_name: str
    client_phone: str
    client_telegram_id: Optional[int]
    master_id: int
    master_name: str
    service_name: str
    service_price: float
    comment: Optional[str]
    created_at: Optional[str]


class AdminSingleBlockResponse(BaseModel):
    success: bool
    id: int
    master_id: int
    date: str
    start_time: str
    end_time: str
    reason: Optional[str]


class AdminBatchBlockResponse(AdminSingleBlockResponse):
    ids: List[int]


AdminBlockResponse = Union[AdminBatchBlockResponse, AdminSingleBlockResponse]


class AdminUnblockResponse(BaseModel):
    success: bool
    id: int
    message: str


class AdminServiceItem(BaseModel):
    id: int
    category: str
    name: str
    description: Optional[str]
    duration_minutes: int
    price: float
    is_active: bool


class AdminServiceMutationResponse(AdminServiceItem):
    success: bool


class AdminServiceToggleResponse(BaseModel):
    success: bool
    id: int
    name: str
    is_active: bool


class AdminServicePriceResponse(BaseModel):
    success: bool
    id: int
    name: str
    price: float


class AdminServiceDeleteResponse(BaseModel):
    success: bool
    id: int
    name: str
    message: str


class AdminMasterItem(BaseModel):
    id: int
    full_name: str
    specialization: str
    experience_years: int
    is_active: bool
    telegram_username: Optional[str]
    telegram_id: Optional[int]


class AdminMasterMutationResponse(BaseModel):
    success: bool
    id: int
    full_name: str
    specialization: str
    experience_years: int
    is_active: bool
    telegram_username: Optional[str]
    telegram_id: Optional[int] = None


class AdminMasterInviteResponse(BaseModel):
    success: bool
    master_id: int
    master_name: str
    token: str
    deep_link: Optional[str] = None
    expires_at: str


class AdminMasterToggleResponse(BaseModel):
    success: bool
    id: int
    full_name: str
    is_active: bool


class AdminMasterDeleteResponse(BaseModel):
    success: bool
    id: int
    full_name: str
    message: str


class AdminSalonGetResponse(BaseModel):
    salon: Dict[str, Any]
    booking_rules: Dict[str, Any]
    version: Optional[str] = None


class AdminSalonUpdateResponse(BaseModel):
    success: bool
    salon: Dict[str, Any]
    booking_rules: Dict[str, Any]
    version: Optional[str] = None
