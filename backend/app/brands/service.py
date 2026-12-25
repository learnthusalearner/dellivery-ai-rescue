import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import BrandConfig
from app.nlu.schemas import SupportedLanguage
from app.security.audit import record_audit_event

BrandTone = Literal["friendly", "formal", "concise"]
ActionName = Literal["reattempt", "address", "payment_mode", "rto", "opt_out"]

DEFAULT_LANGUAGES: list[SupportedLanguage] = ["en", "hi", "hinglish", "ta"]
DEFAULT_ACTIONS: list[ActionName] = ["reattempt", "address", "payment_mode", "rto", "opt_out"]
DEFAULT_ESCALATION_RULES: dict[str, Any] = {
    "escalate_on_abuse": False,
    "escalate_on_low_confidence": True,
    "escalate_on_disabled_action": True,
    "low_confidence_threshold": 0.70,
}
DEFAULT_REMINDER_CONFIG: dict[str, Any] = {
    "enabled": True,
    "max_reminders": 1,
    "delay_minutes": 120,
}


class EscalationRulesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    escalate_on_abuse: bool = False
    escalate_on_low_confidence: bool = True
    escalate_on_disabled_action: bool = True
    low_confidence_threshold: float = Field(default=0.70, ge=0.0, le=1.0)


class ReminderConfigInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    max_reminders: int = Field(default=1, ge=0, le=1)  # Hard legal/anti-spam ceiling: max 1
    delay_minutes: int = Field(default=120, ge=5, le=1440)


class BrandConfigUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brand_name: str = Field(min_length=1, max_length=128)
    conversation_tone: BrandTone = "friendly"
    supported_languages: list[SupportedLanguage] = Field(default_factory=lambda: list(DEFAULT_LANGUAGES), min_length=1)
    allowed_actions: list[ActionName] = Field(default_factory=lambda: list(DEFAULT_ACTIONS))
    escalation_rules: EscalationRulesInput = Field(default_factory=EscalationRulesInput)
    reminder_config: ReminderConfigInput = Field(default_factory=ReminderConfigInput)

    @field_validator("supported_languages")
    @classmethod
    def dedupe_languages(cls, v: list[SupportedLanguage]) -> list[SupportedLanguage]:
        seen: list[SupportedLanguage] = []
        for lang in v:
            if lang not in seen:
                seen.append(lang)
        return seen

    @field_validator("allowed_actions")
    @classmethod
    def ensure_legal_opt_out_always_enabled(cls, v: list[ActionName]) -> list[ActionName]:
        seen: list[ActionName] = []
        for act in v:
            if act not in seen:
                seen.append(act)
        # Legal requirement: opt_out (STOP) can never be disabled by brand settings
        if "opt_out" not in seen:
            seen.append("opt_out")
        return seen


def slugify_brand_id(brand_name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (brand_name or "default").strip().lower()).strip("-")
    return slug[:64] or "default"


def get_or_create_brand_config(db: Session, brand_name: str) -> BrandConfig:
    """Return persisted BrandConfig for brand_name, creating sensible defaults if absent."""
    bid = slugify_brand_id(brand_name)
    cfg = db.get(BrandConfig, bid)
    if cfg is not None:
        return cfg

    by_name = db.scalar(select(BrandConfig).where(BrandConfig.brand_name == brand_name))
    if by_name is not None:
        return by_name

    cfg = BrandConfig(
        brand_id=bid,
        brand_name=brand_name,
        conversation_tone="friendly",
        supported_languages=list(DEFAULT_LANGUAGES),
        allowed_actions=list(DEFAULT_ACTIONS),
        escalation_rules=dict(DEFAULT_ESCALATION_RULES),
        reminder_config=dict(DEFAULT_REMINDER_CONFIG),
    )
    db.add(cfg)
    db.flush()
    return cfg


def upsert_brand_config(
    db: Session,
    *,
    brand_id: str,
    payload: BrandConfigUpsertRequest,
    actor_id: str,
) -> BrandConfig:
    """Admin upsert of brand-level configuration with audit logging."""
    norm_id = slugify_brand_id(brand_id)
    cfg = db.get(BrandConfig, norm_id)
    if cfg is None:
        cfg = BrandConfig(
            brand_id=norm_id,
            brand_name=payload.brand_name,
            conversation_tone=payload.conversation_tone,
            supported_languages=list(payload.supported_languages),
            allowed_actions=list(payload.allowed_actions),
            escalation_rules=payload.escalation_rules.model_dump(),
            reminder_config=payload.reminder_config.model_dump(),
        )
        db.add(cfg)
    else:
        cfg.brand_name = payload.brand_name
        cfg.conversation_tone = payload.conversation_tone
        cfg.supported_languages = list(payload.supported_languages)
        cfg.allowed_actions = list(payload.allowed_actions)
        cfg.escalation_rules = payload.escalation_rules.model_dump()
        cfg.reminder_config = payload.reminder_config.model_dump()

    record_audit_event(
        db,
        entity_type="brand_config",
        entity_id=norm_id,
        event_type="BRAND_CONFIG_UPDATED",
        actor_type="human_agent",
        actor_id=actor_id,
        metadata={
            "brand_name": payload.brand_name,
            "tone": payload.conversation_tone,
            "supported_languages": payload.supported_languages,
            "allowed_actions": payload.allowed_actions,
        },
    )
    db.commit()
    db.refresh(cfg)
    return cfg


def pick_brand_language(requested: SupportedLanguage, brand_cfg: BrandConfig | None) -> SupportedLanguage:
    """Restrict reply language to the brand's configured supported_languages."""
    if brand_cfg is None or not brand_cfg.supported_languages:
        return requested
    if requested in brand_cfg.supported_languages:
        return requested
    return brand_cfg.supported_languages[0]  # type: ignore[return-value]


def apply_brand_tone(text: str, tone: str | None) -> str:
    """Apply configured conversation tone dynamically without hardcoding brand rules."""
    if not text or not tone or tone == "friendly":
        return text
    if tone == "formal":
        return f"Dear Customer, {text}"
    if tone == "concise":
        # Strip polite filler prefixes for concise mode
        return re.sub(r"^(?:Friendly reminder:\s*|Please confirm:\s*)", "", text)
    return text


def serialize_brand_config(cfg: BrandConfig) -> dict[str, Any]:
    return {
        "brand_id": cfg.brand_id,
        "brand_name": cfg.brand_name,
        "conversation_tone": cfg.conversation_tone,
        "supported_languages": cfg.supported_languages,
        "allowed_actions": cfg.allowed_actions,
        "escalation_rules": cfg.escalation_rules,
        "reminder_config": cfg.reminder_config,
        "updated_at": cfg.updated_at.isoformat(),
    }
