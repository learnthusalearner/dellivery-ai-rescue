import httpx
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import AuditEvent, BrandConfig, Conversation, NDREvent, ResolutionAttempt
from app.decision.engine import DeterministicResolutionEngine
from app.ingestion.service import ingest_ndr_event
from app.nlu.engine import ConversationContext, MultilingualConversationEngine
from app.tms.client import TMSClient
from app.tms.schemas import TMSNdrEvent


def _make_ndr(ndr_id: str, awb: str, brand: str, phone: str, lang: str | None = None, city: str = "Chennai") -> TMSNdrEvent:
    return TMSNdrEvent.model_validate(
        {
            "ndr_id": ndr_id,
            "awb": awb,
            "brand": brand,
            "reason_code": "COD_NOT_READY",
            "courier_remark": "Customer did not have cash",
            "attempt_no": 1,
            "attempted_at": "2026-12-25T10:00:00Z",
            "payment_mode": "COD",
            "cod_amount": 1299,
            "customer": {"name": "Brand Test User", "phone": phone, "preferred_language": lang},
            "address": {"line1": "12, Anna Salai", "city": city, "pincode": "600020"},
            "items": [{"sku": "SKU1", "name": "Product", "qty": 1}],
        }
    )


def test_brand_admin_api_rbac_and_validation(client: TestClient) -> None:
    payload = {
        "brand_name": "LuxuryWatch",
        "conversation_tone": "formal",
        "supported_languages": ["en"],
        "allowed_actions": ["reattempt", "rto"],  # opt_out omitted -> auto-preserved for legal compliance
        "escalation_rules": {
            "escalate_on_abuse": True,
            "escalate_on_low_confidence": True,
            "escalate_on_disabled_action": True,
            "low_confidence_threshold": 0.75,
        },
        "reminder_config": {"enabled": False, "max_reminders": 0, "delay_minutes": 120},
    }

    # Unauthenticated -> 401
    assert client.put("/api/v1/brands/luxurywatch", json=payload).status_code == 401
    # Agent -> 403 (admin only for PUT)
    agent_h = {"X-Ops-Token": "dev-ops-agent-token"}
    assert client.put("/api/v1/brands/luxurywatch", json=payload, headers=agent_h).status_code == 403

    # Admin -> 200 and opt_out legally preserved
    admin_h = {"X-Ops-Token": "dev-ops-admin-token", "X-Ops-User": "ritu"}
    r_put = client.put("/api/v1/brands/luxurywatch", json=payload, headers=admin_h)
    assert r_put.status_code == 200
    body = r_put.json()
    assert body["brand_id"] == "luxurywatch"
    assert body["conversation_tone"] == "formal"
    assert body["supported_languages"] == ["en"]
    assert "opt_out" in body["allowed_actions"]
    assert "payment_mode" not in body["allowed_actions"]

    # Viewer can read brands
    viewer_h = {"X-Ops-Token": "dev-ops-viewer-token"}
    assert client.get("/api/v1/brands", headers=viewer_h).status_code == 200
    assert client.get("/api/v1/brands/luxurywatch", headers=viewer_h).json()["brand_name"] == "LuxuryWatch"

    # Rejects max_reminders > 1
    bad = {**payload, "reminder_config": {"enabled": True, "max_reminders": 3, "delay_minutes": 60}}
    assert client.put("/api/v1/brands/luxurywatch", json=bad, headers=admin_h).status_code == 422


def test_multiple_brands_enforce_actions_languages_tone_and_reminders(client: TestClient, db_session: Session) -> None:
    admin_h = {"X-Ops-Token": "dev-ops-admin-token", "X-Ops-User": "ritu"}

    # Brand 1: LuxuryWatch — English-only, formal tone, prepaid DISABLED, reminders DISABLED
    client.put(
        "/api/v1/brands/luxurywatch",
        headers=admin_h,
        json={
            "brand_name": "LuxuryWatch",
            "conversation_tone": "formal",
            "supported_languages": ["en"],
            "allowed_actions": ["reattempt", "rto"],
            "escalation_rules": {
                "escalate_on_abuse": False,
                "escalate_on_low_confidence": True,
                "escalate_on_disabled_action": True,
                "low_confidence_threshold": 0.70,
            },
            "reminder_config": {"enabled": False, "max_reminders": 0, "delay_minutes": 120},
        },
    )

    # Brand 2: TamilCraft — Tamil + English, friendly tone, prepaid ENABLED, escalate_on_abuse=True
    client.put(
        "/api/v1/brands/tamilcraft",
        headers=admin_h,
        json={
            "brand_name": "TamilCraft",
            "conversation_tone": "friendly",
            "supported_languages": ["ta", "en"],
            "allowed_actions": ["reattempt", "payment_mode", "rto"],
            "escalation_rules": {
                "escalate_on_abuse": True,
                "escalate_on_low_confidence": True,
                "escalate_on_disabled_action": True,
                "low_confidence_threshold": 0.70,
            },
            "reminder_config": {"enabled": True, "max_reminders": 1, "delay_minutes": 120},
        },
    )

    tms_calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        tms_calls.append(req.url.path)
        return httpx.Response(
            200,
            json={
                "awb": "AWB_TC1",
                "status": "NDR",
                "next_attempt": None,
                "address": {"line1": "12, Anna Salai", "city": "Chennai", "pincode": "600020"},
                "payment_mode": "PREPAID_PENDING",
                "payment_link": "https://pay.dellivery.example/AWB_TC1",
                "opted_out": False,
            },
        )

    tms = TMSClient(
        settings=Settings(app_env="test", tms_api_key="k", tms_base_url="https://tms.mock.local"),  # type: ignore[arg-type]
        http_client=httpx.Client(base_url="https://tms.mock.local", transport=httpx.MockTransport(handler)),
    )
    nlu = MultilingualConversationEngine()
    engine = DeterministicResolutionEngine(tms)

    # --- Brand 1 (LuxuryWatch): Hinglish prepaid request -> language falls back to 'en', formal tone, action BLOCKED ---
    ing1 = ingest_ndr_event(
        db_session, _make_ndr("NDR_LW1", "AWB_LW1", "LuxuryWatch", "9600000001", lang="hi", city="Delhi"), settings=Settings(app_env="test")
    )
    ndr1 = db_session.get(NDREvent, "NDR_LW1")
    assert ndr1 is not None and ndr1.brand_id == "luxurywatch"

    conv1 = db_session.get(Conversation, ing1.conversation_id)
    assert conv1 is not None
    assert conv1.active_language == "en"  # Restricted to LuxuryWatch's supported_languages=['en']
    conv1.state = "OUTREACH_SENT"
    db_session.commit()

    res_lw = engine.process_nlu_result(db_session, conv1.id, nlu.analyze_turn("UPI link bhej do, abhi pay karta hoon", ConversationContext()))
    assert res_lw.conversation_state == "ESCALATED_TO_OPS"
    assert res_lw.escalated_to_ops is True
    assert res_lw.reply_text is not None and res_lw.reply_text.startswith("Dear Customer,")
    assert len(tms_calls) == 0  # Disabled action NEVER executed!
    assert db_session.query(ResolutionAttempt).filter_by(ndr_id="NDR_LW1", status="REJECTED").count() == 1
    assert db_session.query(AuditEvent).filter_by(event_type="ACTION_BLOCKED_BRAND_POLICY").count() == 1

    # Brand 1 no-response: reminders disabled -> escalates immediately with 0 reminders
    ing1b = ingest_ndr_event(
        db_session, _make_ndr("NDR_LW2", "AWB_LW2", "LuxuryWatch", "9600000002"), settings=Settings(app_env="test")
    )
    conv1b = db_session.get(Conversation, ing1b.conversation_id)
    assert conv1b is not None
    conv1b.state = "OUTREACH_SENT"
    db_session.commit()
    nr_lw = engine.handle_no_response(db_session, conv1b.id)
    assert nr_lw.conversation_state == "ESCALATED_TO_OPS"
    assert conv1b.reminder_count == 0

    # --- Brand 2 (TamilCraft): Tamil prepaid request -> ALLOWED & RESOLVED ---
    ing2 = ingest_ndr_event(
        db_session, _make_ndr("NDR_TC1", "AWB_TC1", "TamilCraft", "9600000003", lang="ta", city="Chennai"), settings=Settings(app_env="test")
    )
    conv2 = db_session.get(Conversation, ing2.conversation_id)
    assert conv2 is not None and conv2.active_language == "ta"
    conv2.state = "OUTREACH_SENT"
    db_session.commit()

    ctx2 = ConversationContext(reason_code="COD_NOT_READY", active_language="ta")
    d2a = engine.process_nlu_result(db_session, conv2.id, nlu.analyze_turn("பணம் இல்லை. ஆன்லைனில் செலுத்தலாமா?", ctx2))
    assert d2a.conversation_state == "AWAITING_CONFIRMATION"
    d2b = engine.process_nlu_result(db_session, conv2.id, nlu.analyze_turn("ஆம், சரி", ctx2))
    assert d2b.conversation_state == "RESOLVED"
    assert tms_calls == ["/v1/shipments/AWB_TC1/payment-mode"]

    # Brand 2 abuse -> escalate_on_abuse=True transitions to ESCALATED_TO_OPS (0 TMS calls)
    ing2b = ingest_ndr_event(
        db_session, _make_ndr("NDR_TC2", "AWB_TC2", "TamilCraft", "9600000004", lang="ta"), settings=Settings(app_env="test")
    )
    conv2b = db_session.get(Conversation, ing2b.conversation_id)
    assert conv2b is not None
    conv2b.state = "OUTREACH_SENT"
    db_session.commit()
    ab_tc = engine.process_nlu_result(
        db_session, conv2b.id, nlu.analyze_turn("நீங்கள் பயனற்றவர்கள், தொல்லை செய்யாதீர்கள்.", ConversationContext())
    )
    assert ab_tc.conversation_state == "ESCALATED_TO_OPS" and ab_tc.escalated_to_ops is True

    # Default brand config auto-created for unknown brand
    ing3 = ingest_ndr_event(
        db_session, _make_ndr("NDR_DEF1", "AWB_DEF1", "NewDefaultBrand", "9600000005"), settings=Settings(app_env="test")
    )
    assert ing3.ingested is True
    assert db_session.get(BrandConfig, "newdefaultbrand") is not None
