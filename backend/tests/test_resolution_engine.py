from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.models import (
    AuditEvent,
    Conversation,
    CustomerConsent,
    HumanAgentAssignment,
    Shipment,
    TMSActionLog,
)
from app.decision.engine import DeterministicResolutionEngine
from app.ingestion.service import ingest_ndr_event
from app.nlu.engine import ConversationContext, MultilingualConversationEngine
from app.tms.client import TMSClient
from app.tms.schemas import TMSNdrEvent, TMSSandboxNdrCreateRequest


def _seed_conv(db: Session, ndr_id: str, awb: str, *, phone: str = "9876543210", city: str = "Bengaluru") -> Conversation:
    ev = TMSNdrEvent.model_validate(
        {
            "ndr_id": ndr_id,
            "awb": awb,
            "brand": "boAt",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "courier_remark": "Phone switched off",
            "attempt_no": 1,
            "attempted_at": "2026-12-25T10:00:00Z",
            "payment_mode": "COD",
            "cod_amount": 649,
            "customer": {"name": "Test Customer", "phone": phone, "preferred_language": "en"},
            "address": {"line1": "12, MG Road", "city": city, "pincode": "560038"},
            "items": [{"sku": "SKU1", "name": "Trimmer", "qty": 1}],
        }
    )
    res = ingest_ndr_event(db, ev, source="poll", settings=Settings(app_env="test"))
    conv = db.get(Conversation, res.conversation_id)
    assert conv is not None
    conv.state = "OUTREACH_SENT"
    db.commit()
    return conv


def _mock_tms(handler) -> TMSClient:
    return TMSClient(
        settings=Settings(
            app_env="test",
            tms_api_key="tms_res_test_key",  # type: ignore[arg-type]
            tms_base_url="https://tms.mock.local",
        ),
        http_client=httpx.Client(base_url="https://tms.mock.local", transport=httpx.MockTransport(handler)),
        max_retries=1,
        base_backoff_seconds=0.01,
    )


def _ok_action_body(awb: str, **overrides) -> dict:
    base = {
        "awb": awb,
        "status": "REATTEMPT_SCHEDULED",
        "next_attempt": {"date": "2026-12-26", "slot": "evening"},
        "address": {"line1": "12, MG Road", "city": "Bengaluru", "pincode": "560038"},
        "payment_mode": "COD",
        "payment_link": None,
        "opted_out": False,
    }
    base.update(overrides)
    return base


def test_workflow_a_reschedule_ist_sunday_timeout_and_conflict(db_session: Session) -> None:
    nlu_engine = MultilingualConversationEngine()
    # Saturday 2026-12-26 IST: tomorrow (+1) is Sunday 2026-12-27 (rejected), day after (+2) is Monday 2026-12-28 (allowed)
    ref_sat_utc = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
    tms_calls: list[str] = []
    simulate_timeout = False

    def handler(req: httpx.Request) -> httpx.Response:
        tms_calls.append(f"{req.method} {req.url.path}")
        if simulate_timeout:
            raise httpx.ReadTimeout("simulated timeout")
        return httpx.Response(200, json=_ok_action_body("AWB_A1", next_attempt={"date": "2026-12-28", "slot": "evening"}))

    engine = DeterministicResolutionEngine(_mock_tms(handler))
    conv = _seed_conv(db_session, "NDR_A1", "AWB_A1")
    ctx = ConversationContext()

    # 1. Sunday rejected in IST
    r_sun = engine.process_nlu_result(
        db_session, conv.id, nlu_engine.analyze_turn("Deliver tomorrow evening", ctx, reference_utc=ref_sat_utc), reference_utc=ref_sat_utc
    )
    assert r_sun.conversation_state == "ACTIVE_AI"
    assert r_sun.reply_text is not None and "Sunday" in r_sun.reply_text
    assert len(tms_calls) == 0

    # 2. Valid Monday (+2) -> AWAITING_CONFIRMATION -> Confirm -> RESOLVED
    r_mon = engine.process_nlu_result(
        db_session, conv.id, nlu_engine.analyze_turn("Deliver day after tomorrow evening", ctx, reference_utc=ref_sat_utc), reference_utc=ref_sat_utc
    )
    assert r_mon.conversation_state == "AWAITING_CONFIRMATION"
    assert len(tms_calls) == 0

    r_ok = engine.process_nlu_result(
        db_session, conv.id, nlu_engine.analyze_turn("Yes, correct", ctx, reference_utc=ref_sat_utc), reference_utc=ref_sat_utc
    )
    assert r_ok.conversation_state == "RESOLVED"
    assert r_ok.action_executed == "reattempt"
    assert len(tms_calls) == 1
    assert db_session.query(TMSActionLog).filter_by(ndr_id="NDR_A1", status="SUCCEEDED").count() == 1

    # 3. Timeout on a second NDR -> UNKNOWN_TIMEOUT, never claims success, remains ACTION_PENDING
    conv2 = _seed_conv(db_session, "NDR_A2", "AWB_A2", phone="9876543211")
    ctx2 = ConversationContext()
    engine.process_nlu_result(
        db_session, conv2.id, nlu_engine.analyze_turn("Deliver day after tomorrow evening", ctx2, reference_utc=ref_sat_utc), reference_utc=ref_sat_utc
    )
    simulate_timeout = True
    r_to = engine.process_nlu_result(
        db_session, conv2.id, nlu_engine.analyze_turn("Yes, correct", ctx2, reference_utc=ref_sat_utc), reference_utc=ref_sat_utc
    )
    assert r_to.conversation_state == "ACTION_PENDING"
    assert r_to.execution_result is not None and r_to.execution_result.status == "UNKNOWN_TIMEOUT"
    assert "confirmed" not in (r_to.reply_text or "").lower()

    # 4. Conflicting RTO on NDR_A1 (already has SUCCEEDED reattempt) is blocked
    conflict_res = engine._executor.execute_action(
        db_session, ndr_id="NDR_A1", awb="AWB_A1", conversation_id=conv.id, action_type="rto", payload={"reason": "test"}
    )
    assert conflict_res.status == "CONFLICT"


def test_workflow_b_address_correction_pincode_validation(db_session: Session) -> None:
    nlu_engine = MultilingualConversationEngine()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/pincodes/999999":
            return httpx.Response(200, json={"pincode": "999999", "valid": True, "serviceable": False})
        if req.url.path == "/v1/pincodes/560038":
            return httpx.Response(200, json={"pincode": "560038", "valid": True, "serviceable": True})
        if req.url.path.endswith("/address"):
            return httpx.Response(
                200,
                json=_ok_action_body(
                    "AWB_B1",
                    status="NDR",
                    address={"line1": "Flat 302, Shanti Apartments", "landmark": "SBI ATM", "city": "Bengaluru", "pincode": "560038"},
                ),
            )
        raise AssertionError(f"Unexpected request: {req.url}")

    engine = DeterministicResolutionEngine(_mock_tms(handler))
    conv = _seed_conv(db_session, "NDR_B1", "AWB_B1", phone="9876543212")
    ctx = ConversationContext(reason_code="ADDRESS_ISSUE")

    # 1. Unserviceable pincode 999999 rejected via GET /v1/pincodes/999999
    r1 = engine.process_nlu_result(
        db_session,
        conv.id,
        nlu_engine.analyze_turn("The address is wrong. It is Flat 302, Shanti Apartments, near SBI ATM, pincode 999999", ctx),
    )
    assert r1.conversation_state == "ACTIVE_AI"
    assert "not serviceable" in (r1.reply_text or "").lower()

    # 2. Valid serviceable pincode 560038 -> AWAITING_CONFIRMATION -> Confirm -> RESOLVED
    r2 = engine.process_nlu_result(db_session, conv.id, nlu_engine.analyze_turn("Sorry, 560038", ctx))
    assert r2.conversation_state == "AWAITING_CONFIRMATION"

    r3 = engine.process_nlu_result(db_session, conv.id, nlu_engine.analyze_turn("Yes, correct", ctx))
    assert r3.conversation_state == "RESOLVED"
    assert r3.action_executed == "address"


def test_workflow_c_prepaid_no_fabricated_link(db_session: Session) -> None:
    nlu_engine = MultilingualConversationEngine()

    def handler(_req: httpx.Request) -> httpx.Response:
        # Return payment_link=None to verify engine NEVER fabricates a URL
        return httpx.Response(
            200, json=_ok_action_body("AWB_C1", status="NDR", payment_mode="PREPAID_PENDING", payment_link=None)
        )

    engine = DeterministicResolutionEngine(_mock_tms(handler))
    conv = _seed_conv(db_session, "NDR_C1", "AWB_C1", phone="9876543213")
    ctx = ConversationContext(reason_code="COD_NOT_READY")

    r1 = engine.process_nlu_result(db_session, conv.id, nlu_engine.analyze_turn("Send me a UPI link, I will pay now", ctx))
    assert r1.conversation_state == "AWAITING_CONFIRMATION"

    r2 = engine.process_nlu_result(db_session, conv.id, nlu_engine.analyze_turn("Yes, correct", ctx))
    assert r2.conversation_state == "RESOLVED"
    assert r2.action_executed == "payment_mode"
    assert "http" not in (r2.reply_text or "").lower()


def test_workflows_d_e_rto_never_forces_reattempt(db_session: Session) -> None:
    nlu_engine = MultilingualConversationEngine()
    actions_called: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        actions_called.append(req.url.path)
        return httpx.Response(200, json=_ok_action_body("AWB_D1", status="RTO_CONFIRMED", next_attempt=None))

    engine = DeterministicResolutionEngine(_mock_tms(handler))
    conv = _seed_conv(db_session, "NDR_D1", "AWB_D1", phone="9876543214")
    ctx = ConversationContext(reason_code="CUSTOMER_REFUSED")

    # D. NEVER_ORDERED asks clarification/confirmation first, then executes RTO
    r1 = engine.process_nlu_result(db_session, conv.id, nlu_engine.analyze_turn("I never ordered this. Cancel it.", ctx))
    assert r1.conversation_state == "AWAITING_CONFIRMATION"
    assert "family" in (r1.reply_text or "").lower()

    r2 = engine.process_nlu_result(db_session, conv.id, nlu_engine.analyze_turn("Yes, correct", ctx))
    assert r2.conversation_state == "RESOLVED"
    assert r2.action_executed == "rto"
    assert actions_called == ["/v1/shipments/AWB_D1/rto"]


def test_workflow_f_opt_out_persists_even_when_tms_fails(db_session: Session) -> None:
    nlu_engine = MultilingualConversationEngine()

    def failing_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "tms_down"})

    engine = DeterministicResolutionEngine(_mock_tms(failing_handler))
    conv = _seed_conv(db_session, "NDR_F1", "AWB_F1", phone="9876543215")
    ctx = ConversationContext()

    r = engine.process_nlu_result(db_session, conv.id, nlu_engine.analyze_turn("STOP", ctx))
    assert r.conversation_state == "OPTED_OUT"
    assert r.execution_result is not None and r.execution_result.status == "FAILED_RETRYABLE"

    # Local opt-out MUST remain permanently active despite TMS 503 failure
    shipment = db_session.get(Shipment, "AWB_F1")
    assert shipment is not None
    consent = db_session.query(CustomerConsent).filter_by(phone_hash=shipment.phone_hash).one()
    assert consent.status == "OPTED_OUT"
    assert consent.tms_sync_status == "PENDING_RETRY"

    # Subsequent messages must produce zero replies
    r_after = engine.process_nlu_result(db_session, conv.id, nlu_engine.analyze_turn("Deliver tomorrow morning", ctx))
    assert r_after.conversation_state == "OPTED_OUT"
    assert r_after.reply_text is None


def test_workflows_g_h_and_human_takeover_guard(db_session: Session) -> None:
    nlu_engine = MultilingualConversationEngine()
    tms_calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal tms_calls
        tms_calls += 1
        return httpx.Response(200, json={})

    engine = DeterministicResolutionEngine(_mock_tms(handler))

    # G. NO_RESPONSE -> 1 reminder, then escalate to ops
    conv_g = _seed_conv(db_session, "NDR_G1", "AWB_G1", phone="9876543216")
    g1 = engine.handle_no_response(db_session, conv_g.id)
    assert g1.conversation_state == "REMINDER_SENT"
    assert g1.reply_text is not None
    g2 = engine.handle_no_response(db_session, conv_g.id)
    assert g2.conversation_state == "ESCALATED_TO_OPS"
    assert g2.escalated_to_ops is True
    assert g2.reply_text is None

    # H. ANGRY_CUSTOMER -> polite closure, zero TMS write-back
    conv_h = _seed_conv(db_session, "NDR_H1", "AWB_H1", phone="9876543217")
    h1 = engine.process_nlu_result(
        db_session, conv_h.id, nlu_engine.analyze_turn("You people are useless idiots, stop wasting my time", ConversationContext())
    )
    assert h1.conversation_state == "CLOSED_POLITELY"
    assert h1.reply_text is not None
    assert tms_calls == 0

    # Human takeover blocks concurrent AI actions
    conv_t = _seed_conv(db_session, "NDR_T1", "AWB_T1", phone="9876543218")
    conv_t.control_mode = "HUMAN"
    db_session.add(HumanAgentAssignment(conversation_id=conv_t.id, agent_id="agent_fatima", is_active=True))
    db_session.commit()

    t_res = engine.process_nlu_result(
        db_session, conv_t.id, nlu_engine.analyze_turn("Deliver tomorrow evening", ConversationContext())
    )
    assert t_res.blocked_by_human_takeover is True
    assert t_res.reply_text is None
    assert tms_calls == 0
    assert db_session.query(AuditEvent).count() >= 1


def test_live_sandbox_end_to_end_reschedule_resolution(db_session: Session) -> None:
    get_settings.cache_clear()
    settings = get_settings()
    if not settings.tms_api_key.get_secret_value().strip():
        pytest.skip("TMS_API_KEY not configured; skipping live resolution test.")

    ist = ZoneInfo("Asia/Kolkata")
    now_ist = datetime.now(ist)
    # Choose tomorrow if not Sunday, else day after tomorrow
    phrase = "Deliver tomorrow evening please" if (now_ist.date() + timedelta(days=1)).weekday() != 6 else "Deliver day after tomorrow evening please"

    with TMSClient(settings=settings, max_retries=5) as tms:
        fresh = tms.create_sandbox_ndr(
            TMSSandboxNdrCreateRequest(reason_code="CUSTOMER_NOT_REACHABLE", language="en", customer_name="E2E Reschedule")
        )
        ingest = ingest_ndr_event(db_session, fresh, source="poll", settings=settings)
        conv = db_session.get(Conversation, ingest.conversation_id)
        assert conv is not None
        conv.state = "OUTREACH_SENT"
        db_session.commit()

        nlu_engine = MultilingualConversationEngine(settings=settings)
        res_engine = DeterministicResolutionEngine(tms)
        ctx = ConversationContext()

        d1 = res_engine.process_nlu_result(db_session, conv.id, nlu_engine.analyze_turn(phrase, ctx))
        assert d1.conversation_state == "AWAITING_CONFIRMATION"

        d2 = res_engine.process_nlu_result(db_session, conv.id, nlu_engine.analyze_turn("Yes, correct", ctx))
        assert d2.conversation_state == "RESOLVED"
        assert d2.execution_result is not None and d2.execution_result.status == "SUCCEEDED"
        assert d2.execution_result.tms_response is not None
        assert d2.execution_result.tms_response.status == "REATTEMPT_SCHEDULED"
