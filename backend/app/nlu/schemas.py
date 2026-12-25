from datetime import date
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SupportedLanguage = Literal["en", "hi", "hinglish", "ta"]
DeliverySlot = Literal["morning", "afternoon", "evening"]
CustomerSentiment = Literal["positive", "neutral", "frustrated", "angry"]
PaymentPreference = Literal["prepaid", "cod"]


class IntentType(str, Enum):
    RESCHEDULE = "RESCHEDULE"
    ADDRESS_CORRECTION = "ADDRESS_CORRECTION"
    SWITCH_TO_PREPAID = "SWITCH_TO_PREPAID"
    NEVER_ORDERED = "NEVER_ORDERED"
    REFUSE_DELIVERY = "REFUSE_DELIVERY"
    OPT_OUT = "OPT_OUT"
    NO_RESPONSE = "NO_RESPONSE"
    ANGRY_CUSTOMER = "ANGRY_CUSTOMER"
    OTHER = "OTHER"


class ExtractedEntities(BaseModel):
    """Structured entities extracted from customer utterances (never invented)."""

    model_config = ConfigDict(extra="forbid")

    day_offset: int | None = None
    requested_date: date | None = None
    requested_slot: DeliverySlot | None = None
    house_number: str | None = None
    address_line1: str | None = None
    landmark: str | None = None
    city: str | None = None
    pincode: str | None = None
    pincode_format_valid: bool | None = None
    payment_preference: PaymentPreference | None = None


class NLUAnalysisResult(BaseModel):
    """Validated structured output from the multilingual conversation engine.

    Never executes TMS operations directly; all fields must be validated by the backend.
    """

    model_config = ConfigDict(extra="forbid")

    language: SupportedLanguage
    intent: IntentType
    sub_intent: str | None = None  # confirmation_yes | confirmation_no | discount_or_refund | off_topic | pincode_correction
    entities: ExtractedEntities = Field(default_factory=ExtractedEntities)
    sentiment: CustomerSentiment = "neutral"
    is_abusive: bool = False
    requests_discount_or_refund: bool = False
    confidence: float = Field(ge=0.0, le=1.0)
    needs_clarification: bool = False
    escalate_to_human: bool = False
    missing_fields: list[str] = Field(default_factory=list)
    clarification_question: str | None = None
    source: Literal["deterministic_opt_out", "local_multilingual", "llm_redacted"] = "local_multilingual"
