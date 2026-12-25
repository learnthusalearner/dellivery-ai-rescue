from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.time_utils import validate_reattempt_date_ist

DeliverySlot = Literal["morning", "afternoon", "evening"]


class ReattemptScheduleInput(BaseModel):
    """Validated input for scheduling a re-attempt (enforces IST window and no Sundays)."""

    model_config = ConfigDict(extra="forbid")

    date: date
    slot: DeliverySlot
    note: str = Field(default="", max_length=255)

    @field_validator("date")
    @classmethod
    def check_ist_window_and_sunday(cls, v: date) -> date:
        ok, err = validate_reattempt_date_ist(v)
        if not ok:
            raise ValueError(err)
        return v


class AddressUpdateInput(BaseModel):
    """Validated input for updating a shipment address (requires house/line1, landmark, 6-digit pincode)."""

    model_config = ConfigDict(extra="forbid")

    line1: str = Field(min_length=5, max_length=255)
    landmark: str = Field(min_length=2, max_length=160)
    city: str = Field(min_length=2, max_length=100)
    pincode: str = Field(pattern=r"^\d{6}$")


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    app_name: str
    environment: str
    database: Literal["ok", "error"]
    database_dialect: str
    alembic_revision: str | None
    delivery_timezone: str
    messaging_provider: str
    tms_configured: bool
    timestamp_utc: datetime
