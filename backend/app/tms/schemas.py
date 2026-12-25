from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.time_utils import validate_reattempt_date_ist

DeliverySlot = Literal["morning", "afternoon", "evening"]
NDRStatusFilter = Literal["open", "closed"]


# --- Shared nested models (verified against live TMS sandbox) ---


class TMSCustomer(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    phone: str
    preferred_language: str | None = None


class TMSAddress(BaseModel):
    model_config = ConfigDict(extra="ignore")

    line1: str
    landmark: str | None = None
    city: str
    pincode: str


class TMSItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sku: str
    name: str
    qty: int = Field(ge=1)


class TMSNextAttempt(BaseModel):
    model_config = ConfigDict(extra="ignore")

    date: date
    slot: DeliverySlot


class TMSTimelineEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    at: datetime
    event: str
    detail: str | None = None


# --- Verified Response Models ---


class TMSNdrEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ndr_id: str
    awb: str
    brand: str
    reason_code: str
    courier_remark: str
    attempt_no: int = Field(ge=1)
    attempted_at: datetime
    payment_mode: str
    cod_amount: int = Field(ge=0)
    customer: TMSCustomer
    address: TMSAddress
    items: list[TMSItem] = Field(default_factory=list)


class TMSNdrPageResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    data: list[TMSNdrEvent]
    page: int
    per_page: int
    total: int
    next_page: int | None = None


class TMSShipmentResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    awb: str
    brand: str
    status: str
    payment_mode: str
    cod_amount: int
    address: TMSAddress
    next_attempt: TMSNextAttempt | None = None
    opted_out: bool = False
    timeline: list[TMSTimelineEntry] = Field(default_factory=list)


class TMSShipmentActionResponse(BaseModel):
    """Verified response returned by /reattempt, /address, /payment-mode, /rto, and /opt-out."""

    model_config = ConfigDict(extra="ignore")

    awb: str
    status: str
    next_attempt: TMSNextAttempt | None = None
    address: TMSAddress
    payment_mode: str
    payment_link: str | None = None
    opted_out: bool = False


class TMSPincodeResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    pincode: str
    valid: bool
    serviceable: bool


class TMSWebhookResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    url: str


# --- Typed Request Models ---


class TMSReattemptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: date
    slot: DeliverySlot
    note: str = Field(default="", max_length=255)

    @field_validator("date")
    @classmethod
    def check_ist_date_rules(cls, v: date) -> date:
        ok, err = validate_reattempt_date_ist(v)
        if not ok:
            raise ValueError(err)
        return v


class TMSAddressUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line1: str = Field(min_length=3, max_length=255)
    landmark: str = Field(min_length=2, max_length=160)
    city: str = Field(min_length=2, max_length=100)
    pincode: str = Field(pattern=r"^\d{6}$")


class TMSPaymentModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["prepaid"] = "prepaid"


class TMSRtoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=2, max_length=255)


class TMSWebhookRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=8, max_length=512)

    @field_validator("url")
    @classmethod
    def check_http_scheme(cls, v: str) -> str:
        if not (v.startswith("https://") or v.startswith("http://")):
            raise ValueError("Webhook URL must start with http:// or https://")
        return v


class TMSSandboxNdrCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason_code: str = Field(min_length=2, max_length=64)
    language: str = Field(default="en", min_length=2, max_length=16)
    customer_name: str = Field(min_length=1, max_length=160)


class TMSWebhookEventPayload(BaseModel):
    """Flexible parser for incoming ndr.created webhook payloads."""

    model_config = ConfigDict(extra="ignore")

    event: str = "ndr.created"
    data: TMSNdrEvent | None = None
    ndr: TMSNdrEvent | None = None
    # Direct flat NDR fields supported if TMS posts NDR object at top level
    ndr_id: str | None = None
    awb: str | None = None
