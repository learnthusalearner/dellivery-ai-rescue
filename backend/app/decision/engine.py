import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.brands.service import apply_brand_tone, get_or_create_brand_config, pick_brand_language
from app.core.time_utils import utc_now, validate_reattempt_date_ist
from app.db.models import (
    AuditEvent,
    BrandConfig,
    Conversation,
    CustomerConsent,
    HumanAgentAssignment,
    NDREvent,
    ResolutionAttempt,
    Shipment,
)
from app.decision.executor import ActionExecutionResult, TMSActionExecutor
from app.decision.guardrails import (
    assert_no_unauthorized_promise,
    confirm_prompt,
    no_promise_reply,
    off_topic_redirect_reply,
    opt_out_confirmation_reply,
    polite_abuse_closure_reply,
    reminder_reply,
    unserviceable_pincode_reply,
)
from app.nlu.engine import generate_clarification_question
from app.nlu.schemas import IntentType, NLUAnalysisResult
from app.timeline.service import append_shipment_timeline_event
from app.tms.client import TMSClient, TMSClientError

logger = logging.getLogger("app.decision.engine")

# Explicit allowed conversation state transitions
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "QUEUED": {"OUTREACH_SENT", "OUTREACH_SIMULATED", "OUTREACH_PENDING_PROVIDER", "SUPPRESSED_OPT_OUT", "ACTIVE_AI", "HUMAN_TAKEOVER"},
    "OUTREACH_SENT": {"REMINDER_SENT", "ACTIVE_AI", "AWAITING_CONFIRMATION", "OPTED_OUT", "CLOSED_POLITELY", "ESCALATED_TO_OPS", "HUMAN_TAKEOVER"},
    "OUTREACH_SIMULATED": {"REMINDER_SENT", "ACTIVE_AI", "AWAITING_CONFIRMATION", "OPTED_OUT", "CLOSED_POLITELY", "ESCALATED_TO_OPS", "HUMAN_TAKEOVER"},
    "OUTREACH_PENDING_PROVIDER": {"OUTREACH_SENT", "ACTIVE_AI", "HUMAN_TAKEOVER", "ESCALATED_TO_OPS"},
    "REMINDER_SENT": {"ACTIVE_AI", "AWAITING_CONFIRMATION", "OPTED_OUT", "CLOSED_POLITELY", "ESCALATED_TO_OPS", "HUMAN_TAKEOVER"},
    "ACTIVE_AI": {"ACTIVE_AI", "AWAITING_CONFIRMATION", "ACTION_PENDING", "OPTED_OUT", "CLOSED_POLITELY", "ESCALATED_TO_OPS", "HUMAN_TAKEOVER"},
    "AWAITING_CONFIRMATION": {"ACTIVE_AI", "ACTION_PENDING", "RESOLVED", "OPTED_OUT", "CLOSED_POLITELY", "ESCALATED_TO_OPS", "HUMAN_TAKEOVER"},
    "ACTION_PENDING": {"RESOLVED", "ESCALATED_TO_OPS", "HUMAN_TAKEOVER"},
    "ESCALATED_TO_OPS": {"HUMAN_TAKEOVER", "RESOLVED", "OPTED_OUT"},
    "HUMAN_TAKEOVER": {"ACTIVE_AI", "ACTION_PENDING", "RESOLVED", "OPTED_OUT", "CLOSED_POLITELY"},
    "RESOLVED": set(),
    "OPTED_OUT": set(),
    "CLOSED_POLITELY": set(),
    "SUPPRESSED_OPT_OUT": set(),
}


@dataclass(frozen=True)
class ResolutionDecision:
    conversation_state: str
    reply_text: str | None
    action_executed: str | None = None
    execution_result: ActionExecutionResult | None = None
    blocked_by_human_takeover: bool = False
    escalated_to_ops: bool = False


class DeterministicResolutionEngine:
    """Deterministic policy & workflow engine consuming structured NLUAnalysisResult outputs.

    Implements workflows A-H with explicit state transitions, DB transactions,
    human takeover guards, pincode/IST validation, and idempotent TMS writes.
    """

    def __init__(self, tms_client: TMSClient) -> None:
        self._tms = tms_client
        self._executor = TMSActionExecutor(tms_client)

    def _transition(self, db: Session, conv: Conversation, target_state: str, reason: str) -> None:
        if conv.state == target_state:
            return
        allowed = ALLOWED_TRANSITIONS.get(conv.state, set())
        if target_state not in allowed:
            raise ValueError(f"Illegal conversation state transition: {conv.state} -> {target_state}")
        prev = conv.state
        conv.state = target_state
        conv.version += 1
        db.add(
            AuditEvent(
                entity_type="conversation",
                entity_id=conv.id,
                event_type="STATE_TRANSITION",
                actor_type="system",
                metadata_redacted={"from": prev, "to": target_state, "reason": reason, "awb": conv.awb},
            )
        )

    def _is_human_controlled(self, db: Session, conv: Conversation) -> bool:
        if conv.control_mode == "HUMAN":
            return True
        active_assignment = db.scalar(
            select(HumanAgentAssignment).where(
                and_(HumanAgentAssignment.conversation_id == conv.id, HumanAgentAssignment.is_active.is_(True))
            )
        )
        return active_assignment is not None

    def _load_brand_config(self, db: Session, conv: Conversation) -> BrandConfig | None:
        ndr = db.get(NDREvent, conv.ndr_id)
        if ndr and ndr.brand_id:
            cfg = db.get(BrandConfig, ndr.brand_id)
            if cfg is not None:
                return cfg
        ship = db.get(Shipment, conv.awb)
        if ship and ship.brand:
            return get_or_create_brand_config(db, ship.brand)
        return None

    def _is_action_allowed(self, brand_cfg: BrandConfig | None, action_type: str) -> bool:
        if action_type == "opt_out":
            return True  # Legal STOP opt-out is always allowed
        if brand_cfg is None or not brand_cfg.allowed_actions:
            return True
        return action_type in brand_cfg.allowed_actions

    def _reject_disabled_action(
        self,
        db: Session,
        conv: Conversation,
        brand_cfg: BrandConfig,
        action_type: str,
        lang: Any,
    ) -> ResolutionDecision:
        db.add(
            ResolutionAttempt(
                conversation_id=conv.id,
                ndr_id=conv.ndr_id,
                action_type=action_type,
                proposed_payload={},
                status="REJECTED",
                rejection_reason=f"Action '{action_type}' is disabled by brand '{brand_cfg.brand_id}' configuration.",
            )
        )
        db.add(
            AuditEvent(
                entity_type="conversation",
                entity_id=conv.id,
                event_type="ACTION_BLOCKED_BRAND_POLICY",
                actor_type="system",
                metadata_redacted={"awb": conv.awb, "brand_id": brand_cfg.brand_id, "action_type": action_type},
            )
        )
        escalate = bool((brand_cfg.escalation_rules or {}).get("escalate_on_disabled_action", True))
        if escalate:
            self._transition(db, conv, "ESCALATED_TO_OPS", f"brand_disabled_{action_type}")
        else:
            self._transition(db, conv, "ACTIVE_AI", f"brand_disabled_{action_type}")
        db.commit()

        raw_msg = (
            f"The '{action_type}' option is not enabled for {brand_cfg.brand_name} orders. "
            "Our NDR support desk will assist you with available delivery options."
            if escalate
            else f"The '{action_type}' option is not available for {brand_cfg.brand_name} orders. "
            "Please let us know if you would like an available alternative."
        )
        return ResolutionDecision(
            conversation_state=conv.state,
            reply_text=assert_no_unauthorized_promise(apply_brand_tone(raw_msg, brand_cfg.conversation_tone)),
            escalated_to_ops=escalate,
        )

    def handle_no_response(self, db: Session, conversation_id: str) -> ResolutionDecision:
        """Workflow G (NO_RESPONSE): respect brand reminder_config (max 1 reminder, then escalate to NDR desk)."""
        conv = db.get(Conversation, conversation_id)
        if conv is None:
            raise ValueError(f"Conversation {conversation_id} not found")

        if self._is_human_controlled(db, conv):
            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=None,
                blocked_by_human_takeover=True,
            )

        if conv.state in {"RESOLVED", "OPTED_OUT", "CLOSED_POLITELY", "SUPPRESSED_OPT_OUT", "ESCALATED_TO_OPS"}:
            return ResolutionDecision(conversation_state=conv.state, reply_text=None)

        brand_cfg = self._load_brand_config(db, conv)
        rem_cfg = (brand_cfg.reminder_config if brand_cfg else None) or {}
        reminders_enabled = bool(rem_cfg.get("enabled", True))
        max_reminders = min(int(rem_cfg.get("max_reminders", 1)), 1)

        lang = pick_brand_language(conv.active_language, brand_cfg)  # type: ignore[arg-type]
        if reminders_enabled and conv.reminder_count < max_reminders:
            conv.reminder_count += 1
            self._transition(db, conv, "REMINDER_SENT", "no_response_single_reminder")
            db.commit()
            reply = apply_brand_tone(reminder_reply(lang, conv.awb), brand_cfg.conversation_tone if brand_cfg else None)
            return ResolutionDecision(conversation_state=conv.state, reply_text=assert_no_unauthorized_promise(reply))

        # Reminder disabled or already sent 1 reminder -> escalate to NDR desk
        self._transition(db, conv, "ESCALATED_TO_OPS", "no_response_after_reminder")
        db.add(
            AuditEvent(
                entity_type="conversation",
                entity_id=conv.id,
                event_type="ESCALATED_NO_REPLY",
                actor_type="system",
                metadata_redacted={"awb": conv.awb, "reminder_count": conv.reminder_count},
            )
        )
        db.commit()
        return ResolutionDecision(conversation_state=conv.state, reply_text=None, escalated_to_ops=True)

    def process_nlu_result(
        self,
        db: Session,
        conversation_id: str,
        nlu: NLUAnalysisResult,
        *,
        reference_utc: datetime | None = None,
    ) -> ResolutionDecision:
        """Consume validated NLUAnalysisResult and execute allowed deterministic workflow."""
        conv = db.get(Conversation, conversation_id)
        if conv is None:
            raise ValueError(f"Conversation {conversation_id} not found")
        shipment = db.get(Shipment, conv.awb)
        if shipment is None:
            raise ValueError(f"Shipment {conv.awb} not found")

        # Human takeover guard: never run concurrent AI actions
        if self._is_human_controlled(db, conv):
            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=None,
                blocked_by_human_takeover=True,
            )

        # Terminal states cannot be mutated
        if conv.state in {"RESOLVED", "OPTED_OUT", "CLOSED_POLITELY", "SUPPRESSED_OPT_OUT"}:
            return ResolutionDecision(conversation_state=conv.state, reply_text=None)

        brand_cfg = self._load_brand_config(db, conv)
        lang = pick_brand_language(nlu.language, brand_cfg)
        conv.active_language = lang
        conv.last_customer_at = utc_now()

        append_shipment_timeline_event(
            db,
            awb=conv.awb,
            ndr_id=conv.ndr_id,
            conversation_id=conv.id,
            event_type="INTENT_DETECTED",
            actor_type="ai",
            payload={
                "intent": nlu.intent.value,
                "sub_intent": nlu.sub_intent,
                "language": nlu.language,
                "confidence": nlu.confidence,
                "sentiment": nlu.sentiment,
            },
        )

        # Workflow F: OPT_OUT (immediate local suppression + TMS opt-out; never resumes on TMS failure)
        if nlu.intent == IntentType.OPT_OUT:
            return self._handle_opt_out(db, conv, shipment, lang)

        # Workflow G: NO_RESPONSE
        if nlu.intent == IntentType.NO_RESPONSE:
            return self.handle_no_response(db, conv.id)

        # Workflow H: ANGRY_CUSTOMER (polite closure, offer ops contact, zero TMS write-back)
        if nlu.intent == IntentType.ANGRY_CUSTOMER or nlu.is_abusive:
            escalate_abuse = bool((brand_cfg.escalation_rules if brand_cfg else {}).get("escalate_on_abuse", False))
            target_state = "ESCALATED_TO_OPS" if escalate_abuse else "CLOSED_POLITELY"
            self._transition(db, conv, target_state, "angry_or_abusive_customer")
            conv.resolution_outcome = "close_politely"
            conv.resolved_at = utc_now()
            db.add(
                AuditEvent(
                    entity_type="conversation",
                    entity_id=conv.id,
                    event_type="CLOSED_POLITELY_ABUSIVE",
                    actor_type="system",
                    metadata_redacted={"awb": conv.awb, "escalated": escalate_abuse},
                )
            )
            db.commit()
            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=assert_no_unauthorized_promise(
                    apply_brand_tone(polite_abuse_closure_reply(lang), brand_cfg.conversation_tone if brand_cfg else None)
                ),
                escalated_to_ops=escalate_abuse,
            )

        # Guardrail: Discount or refund demand -> never promise
        if nlu.requests_discount_or_refund:
            self._transition(db, conv, "ACTIVE_AI", "no_promise_guardrail")
            db.commit()
            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=assert_no_unauthorized_promise(no_promise_reply(lang)),
            )

        # Guardrail: Off-topic redirect
        if nlu.intent == IntentType.OTHER and nlu.sub_intent == "off_topic":
            self._transition(db, conv, "ACTIVE_AI", "off_topic_redirect")
            db.commit()
            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=assert_no_unauthorized_promise(off_topic_redirect_reply(lang)),
            )

        # Confirmation turn for pending validated action
        if conv.state == "AWAITING_CONFIRMATION" and nlu.sub_intent == "confirmation_yes" and conv.pending_action_json:
            pending_type = conv.pending_action_json.get("action_type", "")
            if brand_cfg is not None and not self._is_action_allowed(brand_cfg, pending_type):
                return self._reject_disabled_action(db, conv, brand_cfg, pending_type, lang)
            return self._execute_confirmed_pending_action(db, conv, lang)

        if conv.state == "AWAITING_CONFIRMATION" and nlu.sub_intent == "confirmation_no":
            conv.pending_action_json = None
            self._transition(db, conv, "ACTIVE_AI", "customer_declined_confirmation")
            db.commit()
            reply = nlu.clarification_question or generate_clarification_question(lang, [])
            return ResolutionDecision(conversation_state=conv.state, reply_text=assert_no_unauthorized_promise(reply))

        # Workflow A: RESCHEDULE
        if nlu.intent == IntentType.RESCHEDULE:
            if brand_cfg is not None and not self._is_action_allowed(brand_cfg, "reattempt"):
                return self._reject_disabled_action(db, conv, brand_cfg, "reattempt", lang)
            return self._prepare_reschedule(db, conv, nlu, reference_utc=reference_utc, reply_lang=lang, tone=brand_cfg.conversation_tone if brand_cfg else None)

        # Workflow B: ADDRESS_CORRECTION
        if nlu.intent == IntentType.ADDRESS_CORRECTION:
            if brand_cfg is not None and not self._is_action_allowed(brand_cfg, "address"):
                return self._reject_disabled_action(db, conv, brand_cfg, "address", lang)
            return self._prepare_address_correction(db, conv, shipment, nlu, reply_lang=lang, tone=brand_cfg.conversation_tone if brand_cfg else None)

        # Workflow C: SWITCH_TO_PREPAID
        if nlu.intent == IntentType.SWITCH_TO_PREPAID:
            if brand_cfg is not None and not self._is_action_allowed(brand_cfg, "payment_mode"):
                return self._reject_disabled_action(db, conv, brand_cfg, "payment_mode", lang)
            return self._prepare_prepaid(db, conv, lang, tone=brand_cfg.conversation_tone if brand_cfg else None)

        # Workflow D & E: NEVER_ORDERED / REFUSE_DELIVERY -> RTO confirmation workflow (never force reattempt)
        if nlu.intent in {IntentType.NEVER_ORDERED, IntentType.REFUSE_DELIVERY}:
            if brand_cfg is not None and not self._is_action_allowed(brand_cfg, "rto"):
                return self._reject_disabled_action(db, conv, brand_cfg, "rto", lang)
            return self._prepare_rto(db, conv, nlu.intent, lang, tone=brand_cfg.conversation_tone if brand_cfg else None)

        # Low-confidence / unclear -> clarify or escalate
        if nlu.escalate_to_human:
            self._transition(db, conv, "ESCALATED_TO_OPS", "low_confidence_escalation")
            db.commit()
            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=assert_no_unauthorized_promise(
                    nlu.clarification_question or generate_clarification_question(lang, [])
                ),
                escalated_to_ops=True,
            )

        self._transition(db, conv, "ACTIVE_AI", "clarification_needed")
        db.commit()
        return ResolutionDecision(
            conversation_state=conv.state,
            reply_text=assert_no_unauthorized_promise(
                nlu.clarification_question or generate_clarification_question(lang, nlu.missing_fields)
            ),
        )

    def _handle_opt_out(self, db: Session, conv: Conversation, shipment: Shipment, lang: Any) -> ResolutionDecision:
        # 1. Immediately persist local opt-out suppression BEFORE calling TMS
        consent = db.scalar(select(CustomerConsent).where(CustomerConsent.phone_hash == shipment.phone_hash))
        if consent is None:
            consent = CustomerConsent(
                phone_hash=shipment.phone_hash,
                status="OPTED_OUT",
                last_awb=shipment.awb,
                opt_out_reason="Customer requested STOP/opt-out",
                tms_sync_status="PENDING",
                opted_out_at=utc_now(),
            )
            db.add(consent)
        else:
            consent.status = "OPTED_OUT"
            consent.last_awb = shipment.awb
            consent.opted_out_at = utc_now()
            consent.tms_sync_status = "PENDING"

        self._transition(db, conv, "OPTED_OUT", "customer_opt_out")
        conv.resolution_outcome = "opt_out"
        conv.resolved_at = utc_now()
        db.commit()

        # 2. Call TMS opt-out endpoint; if TMS fails, local suppression remains permanently active
        exec_res = self._executor.execute_action(
            db,
            ndr_id=conv.ndr_id,
            awb=conv.awb,
            conversation_id=conv.id,
            action_type="opt_out",
            payload={},
        )
        consent.tms_sync_status = "SYNCED" if exec_res.status == "SUCCEEDED" else "PENDING_RETRY"
        db.commit()

        return ResolutionDecision(
            conversation_state=conv.state,
            reply_text=assert_no_unauthorized_promise(opt_out_confirmation_reply(lang)),
            action_executed="opt_out",
            execution_result=exec_res,
        )

    def _prepare_reschedule(
        self,
        db: Session,
        conv: Conversation,
        nlu: NLUAnalysisResult,
        *,
        reference_utc: datetime | None = None,
        reply_lang: Any = None,
        tone: str | None = None,
    ) -> ResolutionDecision:
        lang = reply_lang or nlu.language
        req_date = nlu.entities.requested_date
        req_slot = nlu.entities.requested_slot

        if req_date is None or req_slot is None:
            missing = [f for f, v in (("date", req_date), ("slot", req_slot)) if v is None]
            self._transition(db, conv, "ACTIVE_AI", "reschedule_missing_fields")
            db.commit()
            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=assert_no_unauthorized_promise(generate_clarification_question(lang, missing)),
            )

        ok, err = validate_reattempt_date_ist(req_date, reference_utc=reference_utc)
        if not ok:
            self._transition(db, conv, "ACTIVE_AI", "reschedule_invalid_date_ist")
            db.add(
                ResolutionAttempt(
                    conversation_id=conv.id,
                    ndr_id=conv.ndr_id,
                    action_type="reattempt",
                    proposed_payload={"date": req_date.isoformat(), "slot": req_slot},
                    status="REJECTED",
                    rejection_reason=err,
                )
            )
            db.commit()
            sunday_str = req_date.isoformat() if req_date.weekday() == 6 else None
            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=assert_no_unauthorized_promise(
                    generate_clarification_question(lang, ["valid date"], sunday_date=sunday_str)
                ),
            )

        payload = {"date": req_date.isoformat(), "slot": req_slot, "note": "Customer requested via NDR rescue"}
        conv.pending_action_json = {"action_type": "reattempt", "payload": payload}
        db.add(
            ResolutionAttempt(
                conversation_id=conv.id,
                ndr_id=conv.ndr_id,
                action_type="reattempt",
                proposed_payload=payload,
                status="AWAITING_CONFIRMATION",
            )
        )
        append_shipment_timeline_event(
            db,
            awb=conv.awb,
            ndr_id=conv.ndr_id,
            conversation_id=conv.id,
            event_type="RESOLUTION_PROPOSED",
            actor_type="ai",
            operation_status="AWAITING_CONFIRMATION",
            payload={"action_type": "reattempt", "date": req_date.isoformat(), "slot": req_slot},
        )
        self._transition(db, conv, "AWAITING_CONFIRMATION", "reschedule_validated")
        db.commit()
        return ResolutionDecision(
            conversation_state=conv.state,
            reply_text=assert_no_unauthorized_promise(
                apply_brand_tone(confirm_prompt(lang, f"Re-attempt delivery on {req_date.isoformat()} ({req_slot})"), tone)
            ),
        )

    def _prepare_address_correction(
        self,
        db: Session,
        conv: Conversation,
        shipment: Shipment,
        nlu: NLUAnalysisResult,
        *,
        reply_lang: Any = None,
        tone: str | None = None,
    ) -> ResolutionDecision:
        lang = reply_lang or nlu.language
        ent = nlu.entities

        # Never invent missing house number, landmark, or pincode; city may be explicit or from shipment
        line1 = ent.address_line1
        landmark = ent.landmark
        pincode = ent.pincode
        city = ent.city or shipment.city

        missing = []
        if not ent.house_number and not line1:
            missing.append("house_number")
        if not landmark:
            missing.append("landmark")
        if not city:
            missing.append("city")
        if not pincode:
            missing.append("pincode")

        if missing:
            self._transition(db, conv, "ACTIVE_AI", "address_missing_mandatory_fields")
            db.commit()
            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=assert_no_unauthorized_promise(generate_clarification_question(lang, missing)),
            )

        # Validate pincode via GET /v1/pincodes/{pincode} before accepting
        if len(pincode) != 6 or not pincode.isdigit():
            self._transition(db, conv, "ACTIVE_AI", "address_invalid_pincode_format")
            db.add(
                ResolutionAttempt(
                    conversation_id=conv.id,
                    ndr_id=conv.ndr_id,
                    action_type="address",
                    proposed_payload={"pincode": pincode},
                    status="REJECTED",
                    rejection_reason="Invalid 6-digit pincode format",
                )
            )
            db.commit()
            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=assert_no_unauthorized_promise(
                    generate_clarification_question(lang, [], invalid_pincode=pincode)
                ),
            )

        try:
            pin_check = self._tms.check_pincode(pincode)
        except TMSClientError:
            self._transition(db, conv, "ESCALATED_TO_OPS", "pincode_check_tms_unavailable")
            db.commit()
            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=assert_no_unauthorized_promise(
                    "We are temporarily unable to verify your pincode. Our support team will follow up shortly."
                ),
                escalated_to_ops=True,
            )

        if not pin_check.valid or not pin_check.serviceable:
            self._transition(db, conv, "ACTIVE_AI", "address_unserviceable_pincode")
            db.add(
                ResolutionAttempt(
                    conversation_id=conv.id,
                    ndr_id=conv.ndr_id,
                    action_type="address",
                    proposed_payload={"pincode": pincode},
                    status="REJECTED",
                    rejection_reason="Pincode not valid or not serviceable in TMS",
                )
            )
            db.commit()
            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=assert_no_unauthorized_promise(unserviceable_pincode_reply(lang, pincode)),
            )

        payload = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
        conv.pending_action_json = {"action_type": "address", "payload": payload}
        db.add(
            ResolutionAttempt(
                conversation_id=conv.id,
                ndr_id=conv.ndr_id,
                action_type="address",
                proposed_payload={"city": city, "pincode": pincode},
                status="AWAITING_CONFIRMATION",
            )
        )
        append_shipment_timeline_event(
            db,
            awb=conv.awb,
            ndr_id=conv.ndr_id,
            conversation_id=conv.id,
            event_type="RESOLUTION_PROPOSED",
            actor_type="ai",
            operation_status="AWAITING_CONFIRMATION",
            payload={"action_type": "address", "city": city, "pincode": pincode},
        )
        self._transition(db, conv, "AWAITING_CONFIRMATION", "address_validated")
        db.commit()
        return ResolutionDecision(
            conversation_state=conv.state,
            reply_text=assert_no_unauthorized_promise(
                apply_brand_tone(confirm_prompt(lang, f"Update delivery address in {city} (pincode {pincode})"), tone)
            ),
        )

    def _prepare_prepaid(self, db: Session, conv: Conversation, lang: Any, *, tone: str | None = None) -> ResolutionDecision:
        payload = {"mode": "prepaid"}
        conv.pending_action_json = {"action_type": "payment_mode", "payload": payload}
        db.add(
            ResolutionAttempt(
                conversation_id=conv.id,
                ndr_id=conv.ndr_id,
                action_type="payment_mode",
                proposed_payload=payload,
                status="AWAITING_CONFIRMATION",
            )
        )
        append_shipment_timeline_event(
            db,
            awb=conv.awb,
            ndr_id=conv.ndr_id,
            conversation_id=conv.id,
            event_type="RESOLUTION_PROPOSED",
            actor_type="ai",
            operation_status="AWAITING_CONFIRMATION",
            payload={"action_type": "payment_mode", "mode": "prepaid"},
        )
        self._transition(db, conv, "AWAITING_CONFIRMATION", "prepaid_consent_requested")
        db.commit()
        return ResolutionDecision(
            conversation_state=conv.state,
            reply_text=assert_no_unauthorized_promise(
                apply_brand_tone(confirm_prompt(lang, "Switch payment mode from COD to online prepaid payment"), tone)
            ),
        )

    def _prepare_rto(self, db: Session, conv: Conversation, intent: IntentType, lang: Any, *, tone: str | None = None) -> ResolutionDecision:
        reason = "Customer states never ordered" if intent == IntentType.NEVER_ORDERED else "Customer refused delivery"
        payload = {"reason": reason}
        conv.pending_action_json = {"action_type": "rto", "payload": payload}
        db.add(
            ResolutionAttempt(
                conversation_id=conv.id,
                ndr_id=conv.ndr_id,
                action_type="rto",
                proposed_payload=payload,
                status="AWAITING_CONFIRMATION",
            )
        )
        append_shipment_timeline_event(
            db,
            awb=conv.awb,
            ndr_id=conv.ndr_id,
            conversation_id=conv.id,
            event_type="RESOLUTION_PROPOSED",
            actor_type="ai",
            operation_status="AWAITING_CONFIRMATION",
            payload={"action_type": "rto", "reason": reason},
        )
        self._transition(db, conv, "AWAITING_CONFIRMATION", "rto_confirmation_requested")
        db.commit()
        summary = (
            "Cancel and return order (please confirm if neither you nor a family member ordered this)"
            if intent == IntentType.NEVER_ORDERED
            else "Cancel and return this order to sender"
        )
        return ResolutionDecision(
            conversation_state=conv.state,
            reply_text=assert_no_unauthorized_promise(apply_brand_tone(confirm_prompt(lang, summary), tone)),
        )

    def _execute_confirmed_pending_action(self, db: Session, conv: Conversation, lang: Any) -> ResolutionDecision:
        pending = conv.pending_action_json or {}
        action_type = pending["action_type"]
        payload = pending["payload"]

        self._transition(db, conv, "ACTION_PENDING", f"executing_{action_type}")
        db.commit()

        exec_res = self._executor.execute_action(
            db,
            ndr_id=conv.ndr_id,
            awb=conv.awb,
            conversation_id=conv.id,
            action_type=action_type,
            payload=payload,
        )

        if exec_res.status == "SUCCEEDED" and exec_res.tms_response is not None:
            conv.pending_action_json = None
            conv.resolution_outcome = action_type
            conv.resolved_at = utc_now()
            self._transition(db, conv, "RESOLVED", f"tms_confirmed_{action_type}")
            db.commit()

            # Build honest confirmation reply (never fabricate payment links)
            if action_type == "payment_mode":
                link = exec_res.tms_response.payment_link
                msg = (
                    f"Payment mode switched to prepaid. Payment link: {link}"
                    if link
                    else "Payment mode switched to prepaid. You will receive the payment link shortly."
                )
            elif action_type == "reattempt":
                msg = f"Delivery re-attempt confirmed for {payload['date']} ({payload['slot']})."
            elif action_type == "address":
                msg = f"Your updated delivery address (pincode {payload['pincode']}) has been confirmed."
            else:
                msg = "Your order cancellation / return has been confirmed."

            return ResolutionDecision(
                conversation_state=conv.state,
                reply_text=assert_no_unauthorized_promise(msg),
                action_executed=action_type,
                execution_result=exec_res,
            )

        # Uncertain timeout or TMS failure: NEVER claim success to customer!
        if exec_res.status in {"UNKNOWN_TIMEOUT", "FAILED_RETRYABLE"}:
            return ResolutionDecision(
                conversation_state=conv.state,  # remains ACTION_PENDING for safe idempotent retry/reconciliation
                reply_text=assert_no_unauthorized_promise(
                    "We are confirming your request with our delivery system and will update you shortly."
                ),
                action_executed=action_type,
                execution_result=exec_res,
            )

        # Conflict or non-retryable validation failure -> escalate to ops
        self._transition(db, conv, "ESCALATED_TO_OPS", f"action_{exec_res.status.lower()}")
        db.commit()
        return ResolutionDecision(
            conversation_state=conv.state,
            reply_text=assert_no_unauthorized_promise(
                "We could not complete this update automatically. Our NDR support team will assist you shortly."
            ),
            action_executed=action_type,
            execution_result=exec_res,
            escalated_to_ops=True,
        )
