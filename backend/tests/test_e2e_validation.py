from datetime import date, datetime, timedelta, timezone
import json

import httpx
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.routes_webhooks import get_tms_client
from app.config import Settings
from app.core.time_utils import ist_today
from app.db.models import Conversation, CustomerConsent, NDREvent, Shipment, TMSActionLog
from app.decision.engine import DeterministicResolutionEngine
from app.decision.executor import TMSActionExecutor
from app.decision.guardrails import assert_no_unauthorized_promise
from app.ingestion.poller import IncrementalNDRPoller
from app.ingestion.service import ingest_ndr_event
from app.nlu.engine import ConversationContext, MultilingualConversationEngine
from app.nlu.llm_adapter import build_pii_safe_prompt
from app.nlu.schemas import ExtractedEntities, IntentType, NLUAnalysisResult
from app.tms.client import TMSClient
from app.tms.schemas import TMSNdrEvent


def _make_ndr(ndr_id: str, awb: str, *, phone: str, lang: str | None = "en", city: str = "Bengaluru") -> dict:
    return {
        "ndr_id": ndr_id,
        "awb": awb,
        "brand": "boAt",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "courier_remark": "Phone switched off",
        "attempt_no": 1,
        "attempted_at": "2026-12-25T10:00:00Z",
        "payment_mode": "COD",
        "cod_amount": 699,
        "customer": {"name": "E2E User", "phone": phone, "preferred_language": lang},
        "address": {"line1": "Flat 101, Residency Road", "city": city, "pincode": "560038"},
        "items": [{"sku": "SKU1", "name": "Earbuds", "qty": 1}],
    }


def _valid_ist_date() -> date:
    d = ist_today() + timedelta(days=1)
    if d.weekday() == 6:
        d += timedelta(days=1)
    return d


def _sunday_ist_date() -> date:
    d = ist_today()
    while d.weekday() != 6:
        d += timedelta(days=1)
    return d


def _settings() -> Settings:
    return Settings(
        app_env="test",
        tms_api_key="tms_e2e_secret_key",  # type: ignore[arg-type]
        tms_base_url="https://tms.e2e.local",
        tms_rate_limit_per_min=30,
    )


def _ok_resp(awb: str, status: str = "REATTEMPT_SCHEDULED", **extra) -> dict:
    base = {
        "awb": awb,
        "status": status,
        "next_attempt": {"date": _valid_ist_date().isoformat(), "slot": "evening"} if status == "REATTEMPT_SCHEDULED" else None,
        "address": {"line1": "Flat 101, Residency Road", "city": "Bengaluru", "pincode": "560038"},
        "payment_mode": "COD",
        "payment_link": None,
        "opted_out": False,
    }
    base.update(extra)
    return base


def test_e2e_scenarios_1_to_3_poll_webhook_and_duplicate_dedupe(client: TestClient, db_session: Session) -> None:
    """Scenarios 1, 2, 3: Polling, webhook, and duplicate NDR arriving via both."""
    ndr_poll = _make_ndr("NDRE2E_1", "AWBE2E_1", phone="9700000001")
    ndr_both = _make_ndr("NDRE2E_2", "AWBE2E_2", phone="9700000002")

    def handler(req: httpx.Request) -> httpx.Response:
        awb = req.url.params.get("awb")
        if awb == "AWBE2E_2":
            return httpx.Response(200, json={"data": [ndr_both], "page": 1, "per_page": 10, "total": 1, "next_page": None})
        return httpx.Response(200, json={"data": [ndr_poll, ndr_both], "page": 1, "per_page": 50, "total": 2, "next_page": None})

    tms = TMSClient(settings=_settings(), http_client=httpx.Client(base_url="https://tms.e2e.local", transport=httpx.MockTransport(handler)))
    client.app.dependency_overrides[get_tms_client] = lambda: tms  # type: ignore[union-attr]

    # Scenario 2: Webhook arrives first for NDRE2E_2
    r_wh = client.post("/api/v1/webhooks/tms", json={"event": "ndr.created", "data": ndr_both})
    assert r_wh.status_code == 202 and r_wh.json()["ingested"] is True

    # Scenarios 1 & 3: Polling sees both NDRE2E_1 (new) and NDRE2E_2 (duplicate from webhook)
    poller = IncrementalNDRPoller(tms, status="open", per_page=50, settings=_settings())
    summary = poller.poll(db_session)
    assert summary.seen == 2 and summary.ingested == 1 and summary.duplicates == 1
    assert db_session.query(NDREvent).count() == 2
    assert db_session.query(Conversation).count() == 2


def test_e2e_scenarios_4_to_18_all_languages_and_customer_paths(db_session: Session) -> None:
    """Scenarios 4-18: en/hi/hinglish/ta, valid/Sunday/invalid dates, pincode/address, prepaid, never ordered, refuse, STOP, no-reply, abuse."""
    nlu = MultilingualConversationEngine()
    writes: list[tuple[str, str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/v1/pincodes/"):
            pin = req.url.path.rsplit("/", 1)[-1]
            ok = pin == "560038"
            return httpx.Response(200, json={"pincode": pin, "valid": len(pin) == 6, "serviceable": ok})
        parts = req.url.path.strip("/").split("/")
        awb, action = parts[2], parts[3]
        body = json.loads(req.content.decode("utf-8")) if req.content else {}
        writes.append((awb, action, body))
        if action == "payment-mode":
            return httpx.Response(200, json=_ok_resp(awb, status="NDR", payment_mode="PREPAID_PENDING", payment_link=f"https://pay.dellivery.example/{awb}"))
        if action == "rto":
            return httpx.Response(200, json=_ok_resp(awb, status="RTO_CONFIRMED"))
        if action == "opt-out":
            return httpx.Response(200, json=_ok_resp(awb, status="NDR", opted_out=True))
        if action == "address":
            return httpx.Response(200, json=_ok_resp(awb, status="NDR", address=body))
        return httpx.Response(200, json=_ok_resp(awb, status="REATTEMPT_SCHEDULED"))

    tms = TMSClient(settings=_settings(), http_client=httpx.Client(base_url="https://tms.e2e.local", transport=httpx.MockTransport(handler)))
    engine = DeterministicResolutionEngine(tms)

    def seed(idx: int, lang: str = "en") -> Conversation:
        ev = TMSNdrEvent.model_validate(_make_ndr(f"NDRE2E_C{idx}", f"AWBE2E_C{idx}", phone=f"97100000{idx:02d}", lang=lang))
        ing = ingest_ndr_event(db_session, ev, source="poll", settings=_settings())
        c = db_session.get(Conversation, ing.conversation_id)
        assert c is not None
        c.state = "OUTREACH_SENT"
        db_session.commit()
        return c

    # Scenarios 4-8: Valid reattempt across all 4 languages (en, hi, hinglish, ta)
    ref_today = datetime.now(timezone.utc)
    valid_d = _valid_ist_date()
    lang_turns = [
        ("en", "Deliver tomorrow evening please", "Yes, correct"),
        ("hi", "हाँ चाहिए, कल शाम में आ जाइए।", "हाँ, सही है"),
        ("hinglish", "Haan chahiye. kal shaam mein aa jao bhaiya", "Haan sahi hai"),
        ("ta", "ஆம் வேண்டும். நாளை மாலை வாருங்கள்.", "ஆம், சரி"),
    ]
    for i, (lang, t1, t2) in enumerate(lang_turns, start=1):
        c = seed(i, lang)
        ctx = ConversationContext(active_language=lang)  # type: ignore[arg-type]
        r1 = nlu.analyze_turn(t1, ctx, reference_utc=ref_today)
        assert r1.language == lang
        # Use guaranteed valid non-Sunday date if wall-clock tomorrow is Sunday
        r1.entities.requested_date = valid_d
        d1 = engine.process_nlu_result(db_session, c.id, r1, reference_utc=ref_today)
        assert d1.conversation_state == "AWAITING_CONFIRMATION"
        d2 = engine.process_nlu_result(db_session, c.id, nlu.analyze_turn(t2, ctx, reference_utc=ref_today), reference_utc=ref_today)
        assert d2.conversation_state == "RESOLVED"
        assert assert_no_unauthorized_promise(d2.reply_text or "") is not None

    # Scenarios 9 & 10: Sunday delivery rejected + out-of-window invalid date (+5 days) rejected
    c_dates = seed(10)
    sun_nlu = NLUAnalysisResult(
        language="en",
        intent=IntentType.RESCHEDULE,
        entities=ExtractedEntities(requested_date=_sunday_ist_date(), requested_slot="morning"),
        confidence=0.95,
    )
    d_sun = engine.process_nlu_result(db_session, c_dates.id, sun_nlu)
    assert d_sun.conversation_state == "ACTIVE_AI" and "sunday" in (d_sun.reply_text or "").lower()

    far_nlu = NLUAnalysisResult(
        language="en",
        intent=IntentType.RESCHEDULE,
        entities=ExtractedEntities(requested_date=ist_today() + timedelta(days=5), requested_slot="morning"),
        confidence=0.95,
    )
    d_far = engine.process_nlu_result(db_session, c_dates.id, far_nlu)
    assert d_far.conversation_state == "ACTIVE_AI"
    assert not any(w[0] == "AWBE2E_C10" for w in writes)

    # Scenarios 11 & 12: Incorrect pincode rejected (no address write), then valid address updated
    c_addr = seed(11)
    ctx_a = ConversationContext(reason_code="ADDRESS_ISSUE")
    d_bad_pin = engine.process_nlu_result(
        db_session, c_addr.id, nlu.analyze_turn("Address galat hai. Flat 302, Shanti Apartments, SBI ATM ke paas, pincode 40002", ctx_a)
    )
    assert d_bad_pin.conversation_state == "ACTIVE_AI"
    assert not any(w[0] == "AWBE2E_C11" for w in writes)

    d_good_pin = engine.process_nlu_result(db_session, c_addr.id, nlu.analyze_turn("Sorry, 560038 hai", ctx_a))
    assert d_good_pin.conversation_state == "AWAITING_CONFIRMATION"
    d_addr_ok = engine.process_nlu_result(db_session, c_addr.id, nlu.analyze_turn("Haan sahi hai", ctx_a))
    assert d_addr_ok.conversation_state == "RESOLVED"

    # Scenario 13: Prepaid payment
    c_pay = seed(13)
    ctx_p = ConversationContext(reason_code="COD_NOT_READY")
    engine.process_nlu_result(db_session, c_pay.id, nlu.analyze_turn("UPI link bhej do, abhi pay karta hoon", ctx_p))
    d_pay = engine.process_nlu_result(db_session, c_pay.id, nlu.analyze_turn("Haan sahi hai", ctx_p))
    assert d_pay.conversation_state == "RESOLVED" and d_pay.action_executed == "payment_mode"

    # Scenarios 14 & 15: Never ordered + Refuse delivery -> RTO
    for idx, phrase in ((14, "I never ordered this. Cancel it."), (15, "I don't want it anymore, return it")):
        c_rto = seed(idx)
        ctx_r = ConversationContext(reason_code="CUSTOMER_REFUSED")
        engine.process_nlu_result(db_session, c_rto.id, nlu.analyze_turn(phrase, ctx_r))
        d_rto = engine.process_nlu_result(db_session, c_rto.id, nlu.analyze_turn("Yes, correct", ctx_r))
        assert d_rto.conversation_state == "RESOLVED" and d_rto.action_executed == "rto"

    # Scenario 16: STOP -> opted out & suppressed
    c_stop = seed(16)
    ctx_s = ConversationContext()
    d_stop = engine.process_nlu_result(db_session, c_stop.id, nlu.analyze_turn("STOP", ctx_s))
    assert d_stop.conversation_state == "OPTED_OUT"
    assert engine.process_nlu_result(db_session, c_stop.id, nlu.analyze_turn("Tomorrow morning", ctx_s)).reply_text is None
    assert db_session.query(CustomerConsent).filter_by(last_awb="AWBE2E_C16", status="OPTED_OUT").count() == 1

    # Scenario 17: No response -> 1 reminder -> escalate to ops
    c_nr = seed(17)
    assert engine.handle_no_response(db_session, c_nr.id).conversation_state == "REMINDER_SENT"
    assert engine.handle_no_response(db_session, c_nr.id).conversation_state == "ESCALATED_TO_OPS"

    # Scenario 18: Abusive -> polite close, zero TMS writes
    c_ab = seed(18)
    d_ab = engine.process_nlu_result(
        db_session, c_ab.id, nlu.analyze_turn("You people are useless idiots, stop wasting my time", ConversationContext())
    )
    assert d_ab.conversation_state == "CLOSED_POLITELY"
    assert not any(w[0] == "AWBE2E_C18" for w in writes)

    # Verify PII invariant: phone & address scrubbed from LLM prompt
    safe_prompt = str(build_pii_safe_prompt(utterance="Call 9710000001 at Flat 302, Shanti Apartments, Sector 21", reason_code="ADDRESS_ISSUE", active_language="en"))
    assert "9710000001" not in safe_prompt and "Shanti Apartments" not in safe_prompt


def test_e2e_scenarios_19_to_24_flaky_tms_timeout_concurrency_and_takeover(client: TestClient, db_session: Session) -> None:
    """Scenarios 19-24: TMS 429, 500, timeout after write commit, 2 workers on same shipment, human takeover + AI block."""
    valid_d = _valid_ist_date().isoformat()
    server_committed_keys: dict[str, dict] = {}
    attempt_num = 0

    def flaky_handler(req: httpx.Request) -> httpx.Response:
        nonlocal attempt_num
        attempt_num += 1
        idem = req.headers.get("Idempotency-Key") or ""
        if attempt_num == 1:
            return httpx.Response(429, headers={"Retry-After": "0.05"}, json={"error": "rate_limit"})
        if attempt_num == 2:
            return httpx.Response(500, json={"error": "server_err"})
        if attempt_num == 3:
            # Scenario 21: Server processes & commits the write, then network times out before client gets 200!
            server_committed_keys[idem] = _ok_resp("AWBE2E_F1")
            raise httpx.ReadTimeout("timeout after server commit")
        # Attempt 4 (retry with SAME Idempotency-Key): TMS dedupes and returns the committed result without double-booking!
        assert idem in server_committed_keys
        return httpx.Response(200, json=server_committed_keys[idem])

    tms = TMSClient(
        settings=_settings(),
        http_client=httpx.Client(base_url="https://tms.e2e.local", transport=httpx.MockTransport(flaky_handler)),
        max_retries=4,
        base_backoff_seconds=0.01,
    )
    ev = TMSNdrEvent.model_validate(_make_ndr("NDRE2E_F1", "AWBE2E_F1", phone="9720000001"))
    ing = ingest_ndr_event(db_session, ev, source="poll", settings=_settings())
    conv_id = ing.conversation_id
    assert conv_id is not None

    executor = TMSActionExecutor(tms)
    payload = {"date": valid_d, "slot": "evening", "note": "e2e flaky"}

    # Scenarios 19, 20, 21: 429 -> 500 -> timeout after commit -> idempotent retry succeeds with 1 server commit
    r1 = executor.execute_action(db_session, ndr_id="NDRE2E_F1", awb="AWBE2E_F1", conversation_id=conv_id, action_type="reattempt", payload=payload)
    assert r1.status == "SUCCEEDED"
    assert len(server_committed_keys) == 1  # Zero duplicate reattempts!

    # Scenario 22: Second worker attempts to process the same shipment -> blocked as CONFLICT
    r2 = executor.execute_action(db_session, ndr_id="NDRE2E_F1", awb="AWBE2E_F1", conversation_id=conv_id, action_type="reattempt", payload=payload)
    assert r2.status == "CONFLICT"
    assert db_session.query(TMSActionLog).filter_by(ndr_id="NDRE2E_F1", action_type="reattempt").count() == 1

    # Scenarios 23 & 24: Human agent takes over -> AI attempt is blocked
    ev2 = TMSNdrEvent.model_validate(_make_ndr("NDRE2E_T1", "AWBE2E_T1", phone="9720000002"))
    ing2 = ingest_ndr_event(db_session, ev2, source="poll", settings=_settings())
    conv2_id = ing2.conversation_id
    assert conv2_id is not None

    agent_headers = {"X-Ops-Token": "dev-ops-agent-token", "X-Ops-User": "fatima"}
    r_take = client.post(f"/api/v1/conversations/{conv2_id}/takeover", json={"note": "taking over"}, headers=agent_headers)
    assert r_take.status_code == 200 and r_take.json()["control_mode"] == "HUMAN"

    res_engine = DeterministicResolutionEngine(tms)
    ai_attempt = res_engine.process_nlu_result(
        db_session, conv2_id, MultilingualConversationEngine().analyze_turn("Deliver tomorrow evening", ConversationContext())
    )
    assert ai_attempt.blocked_by_human_takeover is True
    assert ai_attempt.reply_text is None
