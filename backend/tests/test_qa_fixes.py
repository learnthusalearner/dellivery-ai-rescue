from fastapi.testclient import TestClient


def test_qa_bug01_ops_inbox_filters_transcript_and_human_agent_reply(client: TestClient) -> None:
    # Seed 2 chat sessions with different brands & languages
    s1 = client.post(
        "/api/v1/chat/sessions",
        json={"customer_name": "Priya", "brand": "boAt", "city": "Bengaluru", "reason_code": "COD_NOT_READY", "language": "en"},
    )
    assert s1.status_code == 201
    cid1 = s1.json()["conversation_id"]
    awb1 = s1.json()["awb"]

    s2 = client.post(
        "/api/v1/chat/sessions",
        json={"customer_name": "Karthik", "brand": "Plum", "city": "Chennai", "reason_code": "ADDRESS_ISSUE", "language": "ta"},
    )
    assert s2.status_code == 201

    agent_h = {"X-Ops-Token": "dev-ops-agent-token", "X-Ops-User": "fatima"}

    # 1. Ops inbox list + filters
    all_list = client.get("/api/v1/conversations", headers=agent_h)
    assert all_list.status_code == 200 and all_list.json()["total"] == 2

    only_ta = client.get("/api/v1/conversations?language=ta&brand=Plum", headers=agent_h)
    assert only_ta.status_code == 200 and only_ta.json()["total"] == 1
    assert only_ta.json()["items"][0]["brand"] == "Plum"

    # 2. Detail includes transcript messages & masked PII
    detail = client.get(f"/api/v1/conversations/{cid1}", headers=agent_h)
    assert detail.status_code == 200
    assert len(detail.json()["messages"]) == 1
    assert detail.json()["masked_address"] == "[REDACTED_ADDRESS]"

    # 3. Manual agent reply rejected while in AI mode (409)
    r_ai = client.post(f"/api/v1/conversations/{cid1}/messages", json={"content": "Hi from ops"}, headers=agent_h)
    assert r_ai.status_code == 409

    # 4. Takeover -> manual agent reply succeeds, no-promise guardrail still enforced (422)
    assert client.post(f"/api/v1/conversations/{cid1}/takeover", json={"note": "handling"}, headers=agent_h).status_code == 200
    r_bad = client.post(
        f"/api/v1/conversations/{cid1}/messages",
        json={"content": "We will give you a 20% off discount right now"},
        headers=agent_h,
    )
    assert r_bad.status_code == 422

    r_ok = client.post(
        f"/api/v1/conversations/{cid1}/messages",
        json={"content": "Hi Priya, Fatima here from Dellivery support. How can I help?"},
        headers=agent_h,
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["sender_type"] == "human_agent"

    # Timeline contains HUMAN_TAKEOVER + human AGENT_REPLY
    tl = client.get(f"/api/v1/shipments/{awb1}/timeline", headers=agent_h)
    assert tl.status_code == 200
    ev_types = {e["event_type"] for e in tl.json()["events"]}
    assert {"AGENT_REPLY", "HUMAN_TAKEOVER"}.issubset(ev_types)


def test_qa_bug02_and_bug03_customer_chat_records_complete_timeline(client: TestClient) -> None:
    s = client.post(
        "/api/v1/chat/sessions",
        json={"customer_name": "Sneha", "brand": "Snitch", "city": "Delhi", "reason_code": "COD_NOT_READY", "language": "hi"},
    )
    cid = s.json()["conversation_id"]
    awb = s.json()["awb"]

    # Prepaid turn + confirmation
    client.post(f"/api/v1/chat/sessions/{cid}/messages", json={"content": "नकद नहीं था। क्या मैं ऑनलाइन भुगतान कर सकता हूँ?"})
    client.post(f"/api/v1/chat/sessions/{cid}/messages", json={"content": "हाँ, सही है"})

    tl = client.get(f"/api/v1/shipments/{awb}/timeline", headers={"X-Ops-Token": "dev-ops-viewer-token"})
    assert tl.status_code == 200
    ev_types = {e["event_type"] for e in tl.json()["events"]}
    assert {
        "AGENT_REPLY",
        "CUSTOMER_MESSAGE",
        "INTENT_DETECTED",
        "RESOLUTION_PROPOSED",
        "TMS_WRITE_ATTEMPT",
        "TMS_WRITE_SUCCEEDED",
        "SHIPMENT_FINAL_STATUS",
    }.issubset(ev_types)


def test_dev_ops_tokens_rejected_in_production(migrated_db_url: str, monkeypatch) -> None:
    from app.config import get_settings
    from app.db.session import create_db_engine, get_db
    from app.main import create_app
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("OPS_ADMIN_TOKEN", "dev-ops-admin-token")
    monkeypatch.setenv("OPS_AGENT_TOKEN", "dev-ops-agent-token")
    monkeypatch.setenv("OPS_VIEWER_TOKEN", "dev-ops-viewer-token")
    get_settings.cache_clear()

    engine = create_db_engine(migrated_db_url)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    def _override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app = create_app()
    app.dependency_overrides[get_db] = _override_db
    with TestClient(app) as prod_client:
        for tok in ("dev-ops-admin-token", "dev-ops-agent-token", "dev-ops-viewer-token"):
            r = prod_client.get("/api/v1/conversations", headers={"X-Ops-Token": tok})
            assert r.status_code == 401
    engine.dispose()
    get_settings.cache_clear()


def test_yes_confirm_and_sunday_weekday_or_iso_date_extraction(client: TestClient) -> None:
    from datetime import timedelta
    from app.core.time_utils import ist_today

    # 1. "Yes, confirm" resolves pending reschedule cleanly (does not escalate to OTHER)
    s1 = client.post(
        "/api/v1/chat/sessions",
        json={"customer_name": "Priya", "brand": "boAt", "city": "Bengaluru", "reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en"},
    )
    assert s1.status_code == 201
    cid1 = s1.json()["conversation_id"]

    d_valid = ist_today() + timedelta(days=1)
    if d_valid.weekday() == 6:
        phrase = "Please deliver day after tomorrow evening"
    else:
        phrase = "Please deliver tomorrow evening"

    r1 = client.post(f"/api/v1/chat/sessions/{cid1}/messages", json={"content": phrase})
    assert r1.status_code == 200
    assert r1.json()["session"]["state"] == "AWAITING_CONFIRMATION"

    r2 = client.post(f"/api/v1/chat/sessions/{cid1}/messages", json={"content": "Yes, confirm"})
    assert r2.status_code == 200
    assert r2.json()["session"]["state"] == "RESOLVED"
    assert r2.json()["session"]["resolution_outcome"] == "reattempt"

    # 2. Weekday name ("Deliver this Sunday morning") & explicit ISO Sunday date are both rejected as Sunday
    s2 = client.post(
        "/api/v1/chat/sessions",
        json={"customer_name": "Arjun", "brand": "boAt", "city": "Bengaluru", "reason_code": "COD_NOT_READY", "language": "en"},
    )
    assert s2.status_code == 201
    cid2 = s2.json()["conversation_id"]

    r_wd = client.post(f"/api/v1/chat/sessions/{cid2}/messages", json={"content": "Deliver this Sunday morning"})
    assert r_wd.status_code == 200
    assert "sunday" in (r_wd.json()["ai_message"]["content"] or "").lower()

    days_to_sun = (6 - ist_today().weekday()) % 7
    next_sun = ist_today() + timedelta(days=days_to_sun)
    r_iso = client.post(
        f"/api/v1/chat/sessions/{cid2}/messages",
        json={"content": f"Deliver on {next_sun.isoformat()} morning"},
    )
    assert r_iso.status_code == 200
    assert "sunday" in (r_iso.json()["ai_message"]["content"] or "").lower()


def test_stop_variants_and_stop_after_escalation_without_false_positive(client: TestClient) -> None:
    # 1. "near bus stop" must NOT trigger STOP opt-out
    s0 = client.post(
        "/api/v1/chat/sessions",
        json={"customer_name": "Neha", "brand": "boAt", "city": "Bengaluru", "reason_code": "ADDRESS_ISSUE", "language": "en"},
    )
    cid0 = s0.json()["conversation_id"]
    r0 = client.post(
        f"/api/v1/chat/sessions/{cid0}/messages",
        json={"content": "Address is Flat 12, near bus stop, pincode 560038"},
    )
    assert r0.status_code == 200
    assert r0.json()["session"]["state"] != "OPTED_OUT"
    assert r0.json()["decision"]["intent"] == "ADDRESS_CORRECTION"

    # 2. "stop again" / "stop please" after escalation must still opt out cleanly
    s1 = client.post(
        "/api/v1/chat/sessions",
        json={"customer_name": "Rohan", "brand": "boAt", "city": "Bengaluru", "reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en"},
    )
    cid1 = s1.json()["conversation_id"]
    # Ambiguous turn -> ESCALATED_TO_OPS
    r_esc = client.post(f"/api/v1/chat/sessions/{cid1}/messages", json={"content": "hmm not sure maybe"})
    assert r_esc.status_code == 200
    assert r_esc.json()["session"]["state"] == "ESCALATED_TO_OPS"

    # Now send "stop again" -> must transition cleanly to OPTED_OUT (never clarify/fallback)
    r_stop = client.post(f"/api/v1/chat/sessions/{cid1}/messages", json={"content": "stop again"})
    assert r_stop.status_code == 200
    assert r_stop.json()["session"]["state"] == "OPTED_OUT"
    assert r_stop.json()["decision"]["intent"] == "OPT_OUT"
