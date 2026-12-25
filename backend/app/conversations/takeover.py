from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.errors import ConflictError, NotFoundError
from app.core.time_utils import utc_now
from app.db.models import BackgroundJob, Conversation, HumanAgentAssignment, Shipment
from app.security.audit import record_audit_event
from app.security.pii import PIIVault
from app.timeline.service import append_shipment_timeline_event

TERMINAL_CONVERSATION_STATES = frozenset({"RESOLVED", "OPTED_OUT", "CLOSED_POLITELY", "SUPPRESSED_OPT_OUT"})


def takeover_conversation(
    db: Session,
    *,
    conversation_id: str,
    agent_id: str,
    reason: str | None = None,
) -> Conversation:
    """Atomically transfer a conversation to human control, pausing AI and cancelling pending outreach jobs."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise NotFoundError(f"Conversation {conversation_id} not found.")
    if conv.state in TERMINAL_CONVERSATION_STATES:
        raise ConflictError(f"Cannot take over terminal conversation in state {conv.state}.")

    # Release any prior active assignment cleanly if re-assigning
    prior_active = db.scalars(
        select(HumanAgentAssignment).where(
            and_(HumanAgentAssignment.conversation_id == conv.id, HumanAgentAssignment.is_active.is_(True))
        )
    ).all()
    for pa in prior_active:
        pa.is_active = False
        pa.released_at = utc_now()

    prev_state = conv.state
    conv.control_mode = "HUMAN"
    conv.state = "HUMAN_TAKEOVER"
    conv.version += 1

    db.add(
        HumanAgentAssignment(
            conversation_id=conv.id,
            agent_id=agent_id,
            handoff_reason=reason,
            is_active=True,
        )
    )

    # Cancel any pending automated outreach/reminder jobs for this NDR
    pending_jobs = db.scalars(
        select(BackgroundJob).where(
            and_(
                BackgroundJob.dedupe_key == f"outreach:{conv.ndr_id}",
                BackgroundJob.status.in_(("PENDING", "RETRY")),
            )
        )
    ).all()
    for job in pending_jobs:
        job.status = "SUCCEEDED"
        job.last_error = "Cancelled due to human takeover"

    record_audit_event(
        db,
        entity_type="conversation",
        entity_id=conv.id,
        event_type="HUMAN_TAKEOVER",
        actor_type="human_agent",
        actor_id=agent_id,
        metadata={"awb": conv.awb, "from_state": prev_state, "reason": reason or ""},
    )
    append_shipment_timeline_event(
        db,
        awb=conv.awb,
        ndr_id=conv.ndr_id,
        conversation_id=conv.id,
        event_type="HUMAN_TAKEOVER",
        actor_type="human_agent",
        actor_id=agent_id,
        operation_status="HUMAN_TAKEOVER",
        payload={"from_state": prev_state, "reason": reason or ""},
    )
    db.commit()
    db.refresh(conv)
    return conv


def resume_ai_control(
    db: Session,
    *,
    conversation_id: str,
    agent_id: str,
    note: str | None = None,
) -> Conversation:
    """Release human control and resume automated AI handling (forbidden on terminal states)."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise NotFoundError(f"Conversation {conversation_id} not found.")
    if conv.state in TERMINAL_CONVERSATION_STATES:
        raise ConflictError(f"Cannot resume AI on terminal conversation in state {conv.state}.")

    active = db.scalars(
        select(HumanAgentAssignment).where(
            and_(HumanAgentAssignment.conversation_id == conv.id, HumanAgentAssignment.is_active.is_(True))
        )
    ).all()
    for assignment in active:
        assignment.is_active = False
        assignment.released_at = utc_now()

    conv.control_mode = "AI"
    conv.state = "ACTIVE_AI"
    conv.version += 1

    record_audit_event(
        db,
        entity_type="conversation",
        entity_id=conv.id,
        event_type="AI_RESUMED",
        actor_type="human_agent",
        actor_id=agent_id,
        metadata={"awb": conv.awb, "note": note or ""},
    )
    append_shipment_timeline_event(
        db,
        awb=conv.awb,
        ndr_id=conv.ndr_id,
        conversation_id=conv.id,
        event_type="HUMAN_HANDBACK",
        actor_type="human_agent",
        actor_id=agent_id,
        operation_status="ACTIVE_AI",
        payload={"note": note or ""},
    )
    db.commit()
    db.refresh(conv)
    return conv


def reveal_pii_audited(
    db: Session,
    *,
    conversation_id: str,
    actor_id: str,
    reason: str,
    settings: Settings | None = None,
) -> dict[str, str]:
    """Decrypt customer phone & address for authorized admin user and record PII-free audit event."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise NotFoundError(f"Conversation {conversation_id} not found.")
    shipment = db.get(Shipment, conv.awb)
    if shipment is None:
        raise NotFoundError(f"Shipment {conv.awb} not found.")

    cfg = settings or get_settings()
    vault = PIIVault(cfg.pii_encryption_key.get_secret_value(), app_env=cfg.app_env)

    # Audit log intentionally stores ZERO decrypted PII
    record_audit_event(
        db,
        entity_type="shipment",
        entity_id=shipment.awb,
        event_type="PII_REVEALED",
        actor_type="human_agent",
        actor_id=actor_id,
        metadata={"conversation_id": conv.id, "reason": reason},
    )
    db.commit()

    return {
        "awb": shipment.awb,
        "phone": vault.decrypt(shipment.phone_encrypted),
        "address_line1": vault.decrypt(shipment.address_encrypted),
    }
