import logging
import uuid
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.errors import NotFoundError
from app.core.time_utils import utc_now
from app.db.models import Conversation, ConversationMessage, NDREvent, Shipment
from app.db.session import get_db
from app.decision.engine import DeterministicResolutionEngine
from app.ingestion.service import ingest_ndr_event
from app.jobs.worker import _INITIAL_OUTREACH_TEMPLATES
from app.nlu.engine import ConversationContext, MultilingualConversationEngine
from app.nlu.schemas import ExtractedEntities, IntentType, SupportedLanguage
from app.timeline.service import append_shipment_timeline_event
from app.tms.client import TMSClient
from app.tms.schemas import TMSNdrEvent, TMSSandboxNdrCreateRequest

logger = logging.getLogger("app.api.chat")

router = APIRouter(prefix="/chat", tags=["customer-chat"])


class CreateChatSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_name: str = Field(default="Aarav Sharma", min_length=1, max_length=120)
    brand: str = Field(default="boAt", min_length=1, max_length=100)
    city: str = Field(default="Bengaluru", min_length=2, max_length=100)
    reason_code: str = Field(default="CUSTOMER_NOT_REACHABLE", min_length=2, max_length=64)
    language: SupportedLanguage = "en"
    cod_amount: int = Field(default=699, ge=0, le=100000)
    use_live_sandbox: bool = False


class SendCustomerMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=1000)


def _build_local_eval_tms_client(settings: Settings) -> TMSClient:
    """Fallback deterministic TMS client for local chat sessions when TMS_API_KEY is unset or local mode is used."""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/v1/pincodes/"):
            pin = req.url.path.rsplit("/", 1)[-1]
            valid = len(pin) == 6 and pin.isdigit() and not pin.startswith("999")
            return httpx.Response(200, json={"pincode": pin, "valid": len(pin) == 6 and pin.isdigit(), "serviceable": valid})
        import json

        body = json.loads(req.content.decode("utf-8")) if req.content else {}
        parts = req.url.path.strip("/").split("/")
        awb = parts[2] if len(parts) > 2 else "DLVCHAT"
        action = parts[3] if len(parts) > 3 else ""
        status_map = {
            "reattempt": "REATTEMPT_SCHEDULED",
            "address": "NDR",
            "payment-mode": "NDR",
            "rto": "RTO_CONFIRMED",
            "opt-out": "NDR",
        }
        return httpx.Response(
            200,
            json={
                "awb": awb,
                "status": status_map.get(action, "NDR"),
                "next_attempt": {"date": body["date"], "slot": body["slot"]} if action == "reattempt" else None,
                "address": {
                    "line1": body.get("line1", "108, Civil Lines"),
                    "landmark": body.get("landmark"),
                    "city": body.get("city", "Bengaluru"),
                    "pincode": body.get("pincode", "560038"),
                },
                "payment_mode": "PREPAID_PENDING" if action == "payment-mode" else "COD",
                "payment_link": f"https://pay.dellivery.example/{awb}" if action == "payment-mode" else None,
                "opted_out": action == "opt-out",
            },
        )

    return TMSClient(
        settings=Settings(
            app_env=settings.app_env,
            tms_api_key="local-chat-fixture",  # type: ignore[arg-type]
            tms_base_url="https://tms.local.chat",
        ),
        http_client=httpx.Client(base_url="https://tms.local.chat", transport=httpx.MockTransport(handler)),
        max_retries=1,
        base_backoff_seconds=0.01,
    )


def get_chat_tms_client(settings: Settings = Depends(get_settings)) -> TMSClient:
    """Use live TMSClient when TMS_API_KEY is configured and app_env != test; otherwise local fixture."""
    if settings.app_env != "test" and settings.tms_api_key.get_secret_value().strip():
        return TMSClient(settings=settings, max_retries=3)
    return _build_local_eval_tms_client(settings)


def _serialize_message(msg: ConversationMessage) -> dict[str, Any]:
    return {
        "id": msg.id,
        "direction": msg.direction,
        "sender_type": msg.sender_type,
        "content": msg.content,
        "detected_language": msg.detected_language,
        "created_at": msg.created_at.isoformat(),
    }


def _serialize_session(
    db: Session,
    conv: Conversation,
    *,
    include_messages: bool = False,
) -> dict[str, Any]:
    shipment = db.get(Shipment, conv.awb)
    ndr = db.get(NDREvent, conv.ndr_id)
    msgs = db.scalars(
        select(ConversationMessage)
        .where(ConversationMessage.conversation_id == conv.id)
        .order_by(ConversationMessage.created_at.asc())
    ).all()

    data: dict[str, Any] = {
        "conversation_id": conv.id,
        "ndr_id": conv.ndr_id,
        "awb": conv.awb,
        "brand": shipment.brand if shipment else "Dellivery",
        "customer_name": shipment.customer_name if shipment else "Customer",
        "city": shipment.city if shipment else "",
        "cod_amount": shipment.cod_amount if shipment else 0,
        "payment_mode": shipment.payment_mode if shipment else "COD",
        "shipment_status": shipment.current_status if shipment else "NDR_OPEN",
        "reason_code": ndr.reason_code if ndr else "CUSTOMER_NOT_REACHABLE",
        "courier_remark": ndr.courier_remark if ndr else "",
        "state": conv.state,
        "control_mode": conv.control_mode,
        "active_language": conv.active_language,
        "resolution_outcome": conv.resolution_outcome,
        "updated_at": conv.updated_at.isoformat(),
        "last_message_preview": msgs[-1].content[:100] if msgs else "",
        "message_count": len(msgs),
    }
    if include_messages:
        data["messages"] = [_serialize_message(m) for m in msgs]
    return data


def _reconstruct_context(db: Session, conv: Conversation, ndr: NDREvent | None) -> ConversationContext:
    recent = db.scalars(
        select(ConversationMessage)
        .where(ConversationMessage.conversation_id == conv.id)
        .order_by(ConversationMessage.created_at.desc())
        .limit(6)
    ).all()
    recent_turns = [
        {"role": "customer" if m.direction == "inbound" else "assistant", "text": m.content}
        for m in reversed(recent)
    ]

    pending_intent: IntentType | None = None
    accumulated = ExtractedEntities()
    pending = conv.pending_action_json or {}

    if "_draft_intent" in pending:
        try:
            pending_intent = IntentType(pending["_draft_intent"])
        except ValueError:
            pending_intent = None
        if isinstance(pending.get("_draft_entities"), dict):
            accumulated = ExtractedEntities.model_validate(pending["_draft_entities"])
    elif "action_type" in pending:
        action_to_intent = {
            "reattempt": IntentType.RESCHEDULE,
            "address": IntentType.ADDRESS_CORRECTION,
            "payment_mode": IntentType.SWITCH_TO_PREPAID,
            "rto": IntentType.REFUSE_DELIVERY,
        }
        pending_intent = action_to_intent.get(pending["action_type"])

    lang: SupportedLanguage = (
        conv.active_language if conv.active_language in {"en", "hi", "hinglish", "ta"} else "en"  # type: ignore[assignment]
    )
    return ConversationContext(
        reason_code=ndr.reason_code if ndr else "CUSTOMER_NOT_REACHABLE",
        active_language=lang,
        pending_intent=pending_intent,
        awaiting_confirmation=(conv.state == "AWAITING_CONFIRMATION"),
        accumulated_entities=accumulated,
        recent_turns=recent_turns,
    )


@router.get("/sessions")
def list_chat_sessions(
    limit: int = Query(default=30, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List shipment conversations available in the customer chat interface."""
    convs = db.scalars(select(Conversation).order_by(Conversation.updated_at.desc()).limit(limit)).all()
    return {"items": [_serialize_session(db, c, include_messages=False) for c in convs]}


@router.post("/sessions", status_code=status.HTTP_201_CREATED)
def create_chat_session(
    body: CreateChatSessionRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    tms_client: TMSClient = Depends(get_chat_tms_client),
) -> dict[str, Any]:
    """Create a live customer chat session (optionally backed by a fresh TMS sandbox NDR)."""
    ndr_event: TMSNdrEvent | None = None
    if body.use_live_sandbox and settings.tms_api_key.get_secret_value().strip():
        try:
            tms_lang = "hi" if body.language == "hinglish" else body.language
            ndr_event = tms_client.create_sandbox_ndr(
                TMSSandboxNdrCreateRequest(
                    reason_code=body.reason_code,
                    language=tms_lang,
                    customer_name=body.customer_name,
                )
            )
        except Exception as exc:
            logger.warning("Live sandbox NDR creation failed; falling back to local eval session: %s", type(exc).__name__)

    if ndr_event is None:
        suffix = uuid.uuid4().hex[:8].upper()
        phone_digits = f"9{str(uuid.uuid4().int)[:9]}"
        remark_map = {
            "CUSTOMER_NOT_REACHABLE": "Phone switched off, no answer at door",
            "ADDRESS_ISSUE": "Address incomplete, house number or landmark needed",
            "COD_NOT_READY": "Customer did not have cash ready",
            "CUSTOMER_REFUSED": "Refused at door",
            "FUTURE_DELIVERY_REQUESTED": "Customer asked to deliver later",
        }
        ndr_event = TMSNdrEvent.model_validate(
            {
                "ndr_id": f"NDRCHAT{suffix}",
                "awb": f"DLVCHAT{suffix}",
                "brand": body.brand,
                "reason_code": body.reason_code,
                "courier_remark": remark_map.get(body.reason_code, "Delivery attempt failed"),
                "attempt_no": 1,
                "attempted_at": utc_now().isoformat(),
                "payment_mode": "COD",
                "cod_amount": body.cod_amount,
                "customer": {
                    "name": body.customer_name,
                    "phone": phone_digits,
                    "preferred_language": body.language,
                },
                "address": {
                    "line1": "108, Civil Lines",
                    "city": body.city,
                    "pincode": "560038",
                },
                "items": [{"sku": "SKU1001", "name": "Order Item", "qty": 1}],
            }
        )

    ing = ingest_ndr_event(db, ndr_event, source="chat_eval", settings=settings)
    conv = db.get(Conversation, ing.conversation_id)
    assert conv is not None
    conv.active_language = body.language
    conv.state = "OUTREACH_SIMULATED"

    greeting_tpl = _INITIAL_OUTREACH_TEMPLATES.get(body.language, _INITIAL_OUTREACH_TEMPLATES["en"])
    greeting = greeting_tpl.format(name=ndr_event.customer.name, brand=ndr_event.brand, awb=ndr_event.awb)
    db.add(
        ConversationMessage(
            conversation_id=conv.id,
            direction="outbound",
            sender_type="ai",
            content=greeting,
            detected_language=body.language,
        )
    )
    append_shipment_timeline_event(
        db,
        awb=conv.awb,
        ndr_id=conv.ndr_id,
        conversation_id=conv.id,
        event_type="AGENT_REPLY",
        actor_type="ai",
        payload={"language": body.language, "text": greeting},
    )
    db.commit()
    db.refresh(conv)
    return _serialize_session(db, conv, include_messages=True)


@router.get("/sessions/{conversation_id}")
def get_chat_session(
    conversation_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Fetch a shipment conversation and its complete message history."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise NotFoundError(f"Chat session {conversation_id} not found.")
    return _serialize_session(db, conv, include_messages=True)


@router.post("/sessions/{conversation_id}/messages")
def post_customer_message(
    conversation_id: str,
    body: SendCustomerMessageRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    tms_client: TMSClient = Depends(get_chat_tms_client),
) -> dict[str, Any]:
    """Process an inbound customer message through the real multilingual NLU and deterministic resolution engine."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise NotFoundError(f"Chat session {conversation_id} not found.")
    ndr = db.get(NDREvent, conv.ndr_id)

    ctx = _reconstruct_context(db, conv, ndr)
    nlu_engine = MultilingualConversationEngine(settings=settings)
    nlu_result = nlu_engine.analyze_turn(body.content, ctx)

    # Persist inbound customer message
    cust_msg = ConversationMessage(
        conversation_id=conv.id,
        direction="inbound",
        sender_type="customer",
        content=body.content.strip(),
        detected_language=nlu_result.language,
    )
    db.add(cust_msg)
    append_shipment_timeline_event(
        db,
        awb=conv.awb,
        ndr_id=conv.ndr_id,
        conversation_id=conv.id,
        event_type="CUSTOMER_MESSAGE",
        actor_type="customer",
        payload={"language": nlu_result.language, "text": body.content.strip()},
    )
    db.commit()
    db.refresh(cust_msg)

    # Run deterministic resolution engine (uses local fixture for DLVCHAT* local eval AWBs, live TMS for sandbox AWBs)
    effective_tms = _build_local_eval_tms_client(settings) if conv.awb.startswith("DLVCHAT") else tms_client
    res_engine = DeterministicResolutionEngine(effective_tms)
    decision = res_engine.process_nlu_result(db, conv.id, nlu_result)

    # Persist draft entities when multi-turn clarification is in progress (e.g. invalid pincode -> correction turn)
    db.refresh(conv)
    if conv.state == "ACTIVE_AI" and nlu_result.intent == IntentType.ADDRESS_CORRECTION:
        conv.pending_action_json = {
            "_draft_intent": nlu_result.intent.value,
            "_draft_entities": nlu_result.entities.model_dump(mode="json"),
        }
        db.commit()

    ai_msg_data: dict[str, Any] | None = None
    if decision.reply_text:
        ai_msg = ConversationMessage(
            conversation_id=conv.id,
            direction="outbound",
            sender_type="ai",
            content=decision.reply_text,
            detected_language=nlu_result.language,
        )
        db.add(ai_msg)
        append_shipment_timeline_event(
            db,
            awb=conv.awb,
            ndr_id=conv.ndr_id,
            conversation_id=conv.id,
            event_type="AGENT_REPLY",
            actor_type="ai",
            payload={"language": nlu_result.language, "text": decision.reply_text},
        )
        db.commit()
        db.refresh(ai_msg)
        ai_msg_data = _serialize_message(ai_msg)

    db.refresh(conv)
    return {
        "session": _serialize_session(db, conv, include_messages=True),
        "customer_message": _serialize_message(cust_msg),
        "ai_message": ai_msg_data,
        "decision": {
            "state": decision.conversation_state,
            "detected_language": nlu_result.language,
            "intent": nlu_result.intent.value,
            "confidence": nlu_result.confidence,
            "action_executed": decision.action_executed,
            "escalated_to_ops": decision.escalated_to_ops,
            "blocked_by_human_takeover": decision.blocked_by_human_takeover,
        },
    }
