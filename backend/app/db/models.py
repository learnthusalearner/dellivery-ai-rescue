import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.time_utils import utc_now
from app.db.base import Base


def _uuid() -> str:
    return str(uuid.uuid4())


class BrandConfig(Base):
    """Database-backed per-brand configuration for tone, languages, allowed actions, escalation, and reminders."""

    __tablename__ = "brand_configs"

    brand_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    brand_name: Mapped[str] = mapped_column(String(128), nullable=False, unique=True, index=True)
    conversation_tone: Mapped[str] = mapped_column(String(24), nullable=False, default="friendly")
    supported_languages: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=lambda: ["en", "hi", "hinglish", "ta"]
    )
    allowed_actions: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=lambda: ["reattempt", "address", "payment_mode", "rto", "opt_out"]
    )
    escalation_rules: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
        default=lambda: {
            "escalate_on_abuse": False,
            "escalate_on_low_confidence": True,
            "escalate_on_disabled_action": True,
            "low_confidence_threshold": 0.70,
        },
    )
    reminder_config: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
        default=lambda: {"enabled": True, "max_reminders": 1, "delay_minutes": 120},
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        CheckConstraint("conversation_tone IN ('friendly', 'formal', 'concise')", name="ck_brand_tone"),
    )


class Shipment(Base):
    """Shipment master record; stores PII encrypted at rest and phone_hash for lookups."""

    __tablename__ = "shipments"

    awb: Mapped[str] = mapped_column(String(64), primary_key=True)
    brand: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    payment_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="COD")
    cod_amount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    current_status: Mapped[str] = mapped_column(String(64), nullable=False, default="NDR_OPEN", index=True)

    customer_name: Mapped[str] = mapped_column(String(160), nullable=False)
    phone_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    phone_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    address_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    city: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    pincode: Mapped[str] = mapped_column(String(12), nullable=False, index=True)
    preferred_language: Mapped[str | None] = mapped_column(String(16), nullable=True)

    items_json: Mapped[list[dict]] = mapped_column(JSON, nullable=False, default=list)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    ndr_events: Mapped[list["NDREvent"]] = relationship(back_populates="shipment")
    conversations: Mapped[list["Conversation"]] = relationship(back_populates="shipment")


class NDREvent(Base):
    """Non-Delivery Report event ingested from TMS (ndr_id PK prevents duplicate ingestion)."""

    __tablename__ = "ndr_events"

    ndr_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    awb: Mapped[str] = mapped_column(
        String(64), ForeignKey("shipments.awb", ondelete="RESTRICT"), nullable=False, index=True
    )
    brand_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("brand_configs.brand_id", ondelete="SET NULL"), nullable=True, index=True
    )
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    courier_remark: Mapped[str] = mapped_column(String(255), nullable=False)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    attempted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    tms_status: Mapped[str] = mapped_column(String(32), nullable=False, default="open", index=True)
    ingestion_source: Mapped[str] = mapped_column(String(32), nullable=False, default="poll")
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    sla_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)

    __table_args__ = (
        CheckConstraint("attempt_no >= 1", name="ck_ndr_attempt_no_positive"),
        Index("ix_ndr_awb_attempt", "awb", "attempt_no"),
    )

    shipment: Mapped["Shipment"] = relationship(back_populates="ndr_events")
    conversation: Mapped["Conversation | None"] = relationship(back_populates="ndr_event", uselist=False)


class Conversation(Base):
    """Rescue conversation tied 1:1 with an NDR event (unique ndr_id)."""

    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    ndr_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("ndr_events.ndr_id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    awb: Mapped[str] = mapped_column(
        String(64), ForeignKey("shipments.awb", ondelete="RESTRICT"), nullable=False, index=True
    )
    state: Mapped[str] = mapped_column(String(48), nullable=False, default="QUEUED", index=True)
    control_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="AI", index=True)
    active_language: Mapped[str] = mapped_column(String(16), nullable=False, default="en")
    reminder_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pending_action_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    resolution_outcome: Mapped[str | None] = mapped_column(String(48), nullable=True, index=True)

    first_outbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_customer_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        CheckConstraint("reminder_count >= 0 AND reminder_count <= 1", name="ck_conv_max_one_reminder"),
        CheckConstraint("control_mode IN ('AI', 'HUMAN')", name="ck_conv_control_mode"),
        Index("ix_conv_state_mode", "state", "control_mode"),
    )

    ndr_event: Mapped["NDREvent"] = relationship(back_populates="conversation")
    shipment: Mapped["Shipment"] = relationship(back_populates="conversations")
    messages: Mapped[list["ConversationMessage"]] = relationship(back_populates="conversation")


class ConversationMessage(Base):
    """Individual inbound or outbound chat message within a conversation."""

    __tablename__ = "conversation_messages"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    direction: Mapped[str] = mapped_column(String(16), nullable=False)  # inbound | outbound
    sender_type: Mapped[str] = mapped_column(String(24), nullable=False)  # customer | ai | human_agent | system
    content: Mapped[str] = mapped_column(Text, nullable=False)
    detected_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    provider_msg_id: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, index=True)

    __table_args__ = (
        CheckConstraint("direction IN ('inbound', 'outbound')", name="ck_msg_direction"),
        CheckConstraint(
            "sender_type IN ('customer', 'ai', 'human_agent', 'system')",
            name="ck_msg_sender_type",
        ),
        Index("ix_msg_conv_created", "conversation_id", "created_at"),
    )

    conversation: Mapped["Conversation"] = relationship(back_populates="messages")


class CustomerConsent(Base):
    """Customer consent and opt-out (STOP) suppression registry keyed by phone_hash."""

    __tablename__ = "customer_consents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    phone_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="OPTED_IN", index=True)
    last_awb: Mapped[str | None] = mapped_column(String(64), nullable=True)
    opt_out_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tms_sync_status: Mapped[str] = mapped_column(String(32), nullable=False, default="NOT_APPLICABLE")
    opted_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        CheckConstraint("status IN ('OPTED_IN', 'OPTED_OUT')", name="ck_consent_status"),
    )


class ResolutionAttempt(Base):
    """Tracks each proposed, validated, confirmed, or rejected resolution attempt."""

    __tablename__ = "resolution_attempts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ndr_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("ndr_events.ndr_id", ondelete="RESTRICT"), nullable=False, index=True
    )
    action_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    proposed_payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PROPOSED", index=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    confirmed_by: Mapped[str | None] = mapped_column(String(32), nullable=True)  # customer | human_agent
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        Index("ix_res_attempt_ndr_status", "ndr_id", "status"),
    )


class TMSActionLog(Base):
    """Transactional outbox & idempotent execution log for all TMS write calls.

    Never stores raw API keys or authorization headers.
    """

    __tablename__ = "tms_action_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    ndr_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("ndr_events.ndr_id", ondelete="RESTRICT"), nullable=False, index=True
    )
    awb: Mapped[str] = mapped_column(
        String(64), ForeignKey("shipments.awb", ondelete="RESTRICT"), nullable=False, index=True
    )
    conversation_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    request_payload_redacted: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        CheckConstraint("attempt_count >= 0", name="ck_tms_action_attempts_nonneg"),
        # Prevent duplicate active/completed writes of the same action_type for the same NDR
        Index(
            "uq_tms_active_ndr_action",
            "ndr_id",
            "action_type",
            unique=True,
            sqlite_where=text(
                "status IN ('PENDING', 'IN_FLIGHT', 'UNKNOWN_TIMEOUT', 'SUCCEEDED', 'SUCCEEDED_RECONCILED')"
            ),
            postgresql_where=text(
                "status IN ('PENDING', 'IN_FLIGHT', 'UNKNOWN_TIMEOUT', 'SUCCEEDED', 'SUCCEEDED_RECONCILED')"
            ),
        ),
    )


class HumanAgentAssignment(Base):
    """Tracks human takeover assignments and handbacks on conversations."""

    __tablename__ = "human_agent_assignments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    agent_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    handoff_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # At most one active human assignment per conversation
        Index(
            "uq_active_agent_assignment",
            "conversation_id",
            unique=True,
            sqlite_where=text("is_active = 1"),
            postgresql_where=text("is_active = true"),
        ),
    )


class AuditEvent(Base):
    """Immutable, PII-redacted audit trail for compliance and operational debugging."""

    __tablename__ = "audit_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    entity_type: Mapped[str] = mapped_column(String(48), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    actor_type: Mapped[str] = mapped_column(String(24), nullable=False)  # system | ai | human_agent | customer
    actor_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metadata_redacted: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, index=True)

    __table_args__ = (
        Index("ix_audit_entity", "entity_type", "entity_id"),
    )


class CostRecord(Base):
    """Per-conversation LLM, messaging, and infra cost ledger in INR."""

    __tablename__ = "cost_records"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    conversation_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False, index=True)  # llm | messaging | infra
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_inr: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, index=True)

    __table_args__ = (
        CheckConstraint("cost_inr >= 0.0", name="ck_cost_nonneg"),
    )


class BackgroundJob(Base):
    """Persistent, restart-safe background job queue with deduplication and leasing."""

    __tablename__ = "background_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    job_type: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=50, index=True)
    dedupe_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, index=True)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'SUCCEEDED', 'RETRY', 'DEAD_LETTER')",
            name="ck_bg_job_status",
        ),
        Index("ix_bg_job_poll", "status", "priority", "run_after"),
    )


class PollingCheckpoint(Base):
    """Persists incremental NDR polling state for safe restart recovery."""

    __tablename__ = "polling_checkpoints"

    feed_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    next_page: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    last_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="IDLE")
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )



class ShipmentTimelineEvent(Base):
    """Append-only, PII-redacted per-shipment operational timeline."""

    __tablename__ = "shipment_timeline_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    awb: Mapped[str] = mapped_column(
        String(64), ForeignKey("shipments.awb", ondelete="RESTRICT"), nullable=False, index=True
    )
    ndr_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    conversation_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    actor_type: Mapped[str] = mapped_column(String(24), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    operation_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    payload_redacted: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, index=True)

    __table_args__ = (
        Index("ix_timeline_awb_created", "awb", "created_at"),
    )
