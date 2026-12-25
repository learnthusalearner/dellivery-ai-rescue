from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.conversations.takeover import resume_ai_control, reveal_pii_audited, takeover_conversation
from app.core.errors import ConflictError, DomainValidationError, NotFoundError
from app.db.models import Conversation, ConversationMessage, CustomerConsent, NDREvent, Shipment
from app.db.session import get_db
from app.decision.guardrails import assert_no_unauthorized_promise
from app.security.auth import OpsUser, require_ops_role
from app.security.pii import PIIVault, mask_address, mask_phone
from app.timeline.service import append_shipment_timeline_event, get_shipment_timeline

router = APIRouter(prefix="/conversations", tags=["ops-conversations"])
shipments_router = APIRouter(prefix="/shipments", tags=["ops-shipments"])


class TakeoverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(default="", max_length=255)


class AgentMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1, max_length=1000)


class RevealPiiRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=255)


@router.get("")
def list_conversations_ops(
    state: str | None = Query(default=None, max_length=48),
    brand: str | None = Query(default=None, max_length=128),
    language: str | None = Query(default=None, max_length=16),
    control_mode: str | None = Query(default=None, max_length=16),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    _user: OpsUser = Depends(require_ops_role("viewer", "agent", "admin")),
    settings: Settings = Depends(get_settings),
) -> dict:
    """List & filter NDR conversations for the Operations Dashboard (PII masked)."""
    stmt = (
        select(Conversation, Shipment, NDREvent)
        .join(Shipment, Conversation.awb == Shipment.awb)
        .join(NDREvent, Conversation.ndr_id == NDREvent.ndr_id)
    )
    if state:
        stmt = stmt.where(Conversation.state == state)
    if brand:
        stmt = stmt.where(Shipment.brand == brand)
    if language:
        stmt = stmt.where(Conversation.active_language == language)
    if control_mode:
        stmt = stmt.where(Conversation.control_mode == control_mode)

    rows = db.execute(stmt.order_by(Conversation.updated_at.desc()).limit(limit)).all()
    vault = PIIVault(settings.pii_encryption_key.get_secret_value(), app_env=settings.app_env)

    items = []
    for conv, ship, ndr in rows:
        items.append(
            {
                "id": conv.id,
                "ndr_id": conv.ndr_id,
                "awb": conv.awb,
                "brand": ship.brand,
                "city": ship.city,
                "cod_amount": ship.cod_amount,
                "reason_code": ndr.reason_code,
                "state": conv.state,
                "control_mode": conv.control_mode,
                "active_language": conv.active_language,
                "resolution_outcome": conv.resolution_outcome,
                "masked_phone": mask_phone(vault.decrypt(ship.phone_encrypted)),
                "masked_address": mask_address(None),
                "updated_at": conv.updated_at.isoformat(),
            }
        )
    return {"items": items, "total": len(items)}


@router.get("/{conversation_id}")
def get_conversation_safe(
    conversation_id: str,
    db: Session = Depends(get_db),
    user: OpsUser = Depends(require_ops_role("viewer", "agent", "admin")),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Return conversation, shipment summary, and message transcript with PII masked by default."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise NotFoundError(f"Conversation {conversation_id} not found.")
    shipment = db.get(Shipment, conv.awb)
    ndr = db.get(NDREvent, conv.ndr_id)
    msgs = db.scalars(
        select(ConversationMessage)
        .where(ConversationMessage.conversation_id == conv.id)
        .order_by(ConversationMessage.created_at.asc())
    ).all()

    vault = PIIVault(settings.pii_encryption_key.get_secret_value(), app_env=settings.app_env)
    masked_phone = mask_phone(vault.decrypt(shipment.phone_encrypted)) if shipment else "******"
    return {
        "id": conv.id,
        "ndr_id": conv.ndr_id,
        "awb": conv.awb,
        "brand": shipment.brand if shipment else "",
        "city": shipment.city if shipment else "",
        "cod_amount": shipment.cod_amount if shipment else 0,
        "shipment_status": shipment.current_status if shipment else "",
        "reason_code": ndr.reason_code if ndr else "",
        "state": conv.state,
        "control_mode": conv.control_mode,
        "active_language": conv.active_language,
        "resolution_outcome": conv.resolution_outcome,
        "version": conv.version,
        "masked_phone": masked_phone,
        "masked_address": mask_address(None),
        "viewer_role": user.role,
        "messages": [
            {
                "id": m.id,
                "direction": m.direction,
                "sender_type": m.sender_type,
                "content": m.content,
                "detected_language": m.detected_language,
                "created_at": m.created_at.isoformat(),
            }
            for m in msgs
        ],
    }


@router.post("/{conversation_id}/takeover")
def post_takeover(
    conversation_id: str,
    body: TakeoverRequest,
    db: Session = Depends(get_db),
    user: OpsUser = Depends(require_ops_role("agent", "admin")),
) -> dict:
    conv = takeover_conversation(db, conversation_id=conversation_id, agent_id=user.user_id, reason=body.note)
    return {
        "conversation_id": conv.id,
        "state": conv.state,
        "control_mode": conv.control_mode,
        "assigned_agent_id": user.user_id,
        "version": conv.version,
    }


@router.post("/{conversation_id}/resume-ai")
def post_resume_ai(
    conversation_id: str,
    body: TakeoverRequest,
    db: Session = Depends(get_db),
    user: OpsUser = Depends(require_ops_role("agent", "admin")),
) -> dict:
    conv = resume_ai_control(db, conversation_id=conversation_id, agent_id=user.user_id, note=body.note)
    return {
        "conversation_id": conv.id,
        "state": conv.state,
        "control_mode": conv.control_mode,
        "version": conv.version,
    }


@router.post("/{conversation_id}/messages")
def post_human_agent_message(
    conversation_id: str,
    body: AgentMessageRequest,
    db: Session = Depends(get_db),
    user: OpsUser = Depends(require_ops_role("agent", "admin")),
) -> dict:
    """Send a manual Ops agent reply (requires HUMAN takeover mode, enforces STOP & no-promise guardrails)."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise NotFoundError(f"Conversation {conversation_id} not found.")
    if conv.control_mode != "HUMAN":
        raise ConflictError("Conversation must be in HUMAN takeover mode before sending manual agent replies.")
    if conv.state in {"OPTED_OUT", "SUPPRESSED_OPT_OUT"}:
        raise ConflictError("Cannot message a customer who has opted out (STOP).")

    shipment = db.get(Shipment, conv.awb)
    if shipment is not None:
        consent = db.scalar(select(CustomerConsent).where(CustomerConsent.phone_hash == shipment.phone_hash))
        if consent is not None and consent.status == "OPTED_OUT":
            raise ConflictError("Cannot message a customer who has opted out (STOP).")

    try:
        safe_content = assert_no_unauthorized_promise(body.content.strip())
    except ValueError as exc:
        raise DomainValidationError(str(exc)) from exc

    msg = ConversationMessage(
        conversation_id=conv.id,
        direction="outbound",
        sender_type="human_agent",
        content=safe_content,
        detected_language=conv.active_language,
    )
    db.add(msg)
    append_shipment_timeline_event(
        db,
        awb=conv.awb,
        ndr_id=conv.ndr_id,
        conversation_id=conv.id,
        event_type="AGENT_REPLY",
        actor_type="human_agent",
        actor_id=user.user_id,
        payload={"text": safe_content, "language": conv.active_language},
    )
    db.commit()
    db.refresh(msg)
    return {
        "id": msg.id,
        "conversation_id": conv.id,
        "sender_type": msg.sender_type,
        "content": msg.content,
        "created_at": msg.created_at.isoformat(),
    }


@router.post("/{conversation_id}/reveal-pii")
def post_reveal_pii(
    conversation_id: str,
    body: RevealPiiRequest,
    db: Session = Depends(get_db),
    user: OpsUser = Depends(require_ops_role("admin")),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Admin-only audited PII reveal."""
    return reveal_pii_audited(
        db,
        conversation_id=conversation_id,
        actor_id=user.user_id,
        reason=body.reason,
        settings=settings,
    )


@shipments_router.get("/{awb}/timeline")
def get_shipment_timeline_endpoint(
    awb: str,
    db: Session = Depends(get_db),
    _user: OpsUser = Depends(require_ops_role("viewer", "agent", "admin")),
) -> dict:
    """Return the append-only, PII-redacted event timeline for a shipment."""
    data = get_shipment_timeline(db, awb)
    if data is None:
        raise NotFoundError(f"Shipment {awb} not found.")
    return data
