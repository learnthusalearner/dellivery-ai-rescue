from datetime import timedelta

from fastapi.testclient import TestClient

from app.core.time_utils import ist_today


def test_customer_chat_multilingual_sessions_and_history(client: TestClient) -> None:
    # 1. Create 4 shipment sessions (en, hinglish, hi, ta)
    s_en = client.post(
        "/api/v1/chat/sessions",
        json={"customer_name": "Priya", "brand": "boAt", "city": "Bengaluru", "reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en"},
    )
    assert s_en.status_code == 201
    en_id = s_en.json()["conversation_id"]
    assert len(s_en.json()["messages"]) == 1

    s_hing = client.post(
        "/api/v1/chat/sessions",
        json={"customer_name": "Rohit", "brand": "Plum", "city": "Pune", "reason_code": "ADDRESS_ISSUE", "language": "hinglish"},
    )
    assert s_hing.status_code == 201
    hing_id = s_hing.json()["conversation_id"]

    s_ta = client.post(
        "/api/v1/chat/sessions",
        json={"customer_name": "Karthik", "brand": "Bewakoof", "city": "Chennai", "reason_code": "COD_NOT_READY", "language": "ta"},
    )
    assert s_ta.status_code == 201
    ta_id = s_ta.json()["conversation_id"]

    s_hi = client.post(
        "/api/v1/chat/sessions",
        json={"customer_name": "Sneha", "brand": "Snitch", "city": "Lucknow", "reason_code": "CUSTOMER_REFUSED", "language": "hi"},
    )
    assert s_hi.status_code == 201
    hi_id = s_hi.json()["conversation_id"]

    # Multiple shipment conversations listed
    listed = client.get("/api/v1/chat/sessions")
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 4

    # 2. English reschedule conversation (pick non-Sunday offset)
    phrase = "Deliver tomorrow evening please" if (ist_today() + timedelta(days=1)).weekday() != 6 else "Deliver day after tomorrow evening please"
    m1 = client.post(f"/api/v1/chat/sessions/{en_id}/messages", json={"content": phrase})
    assert m1.status_code == 200
    assert m1.json()["decision"]["state"] == "AWAITING_CONFIRMATION"
    assert m1.json()["ai_message"] is not None

    m2 = client.post(f"/api/v1/chat/sessions/{en_id}/messages", json={"content": "Yes, correct"})
    assert m2.status_code == 200
    assert m2.json()["decision"]["state"] == "RESOLVED"
    assert m2.json()["decision"]["action_executed"] == "reattempt"

    # Full history persisted on reload
    hist = client.get(f"/api/v1/chat/sessions/{en_id}")
    assert hist.status_code == 200
    assert len(hist.json()["messages"]) == 5  # greeting + 2 customer + 2 AI

    # 3. Hinglish 3-turn address correction with invalid 5-digit pincode -> corrected 6-digit -> confirm
    h1 = client.post(
        f"/api/v1/chat/sessions/{hing_id}/messages",
        json={"content": "Address galat hai. Flat 302, Shanti Apartments, SBI ATM ke paas, pincode 41102"},
    )
    assert h1.status_code == 200
    assert h1.json()["decision"]["state"] == "ACTIVE_AI"

    h2 = client.post(f"/api/v1/chat/sessions/{hing_id}/messages", json={"content": "Sorry, 560038 hai"})
    assert h2.status_code == 200
    assert h2.json()["decision"]["state"] == "AWAITING_CONFIRMATION"

    h3 = client.post(f"/api/v1/chat/sessions/{hing_id}/messages", json={"content": "Haan sahi hai"})
    assert h3.status_code == 200
    assert h3.json()["decision"]["state"] == "RESOLVED"
    assert h3.json()["decision"]["action_executed"] == "address"

    # 4. Tamil prepaid conversion
    t1 = client.post(f"/api/v1/chat/sessions/{ta_id}/messages", json={"content": "பணம் இல்லை. ஆன்லைனில் செலுத்தலாமா?"})
    assert t1.status_code == 200
    assert t1.json()["decision"]["detected_language"] == "ta"
    assert t1.json()["decision"]["state"] == "AWAITING_CONFIRMATION"

    t2 = client.post(f"/api/v1/chat/sessions/{ta_id}/messages", json={"content": "ஆம், சரி"})
    assert t2.status_code == 200
    assert t2.json()["decision"]["state"] == "RESOLVED"
    assert t2.json()["decision"]["action_executed"] == "payment_mode"

    # 5. Hindi RTO refusal
    r1 = client.post(f"/api/v1/chat/sessions/{hi_id}/messages", json={"content": "अब नहीं चाहिए, वापस ले जाइए।"})
    assert r1.status_code == 200
    assert r1.json()["decision"]["detected_language"] == "hi"
    assert r1.json()["decision"]["state"] == "AWAITING_CONFIRMATION"

    r2 = client.post(f"/api/v1/chat/sessions/{hi_id}/messages", json={"content": "हाँ, सही है"})
    assert r2.status_code == 200
    assert r2.json()["decision"]["state"] == "RESOLVED"
    assert r2.json()["decision"]["action_executed"] == "rto"


def test_customer_chat_stop_opt_out_and_human_takeover(client: TestClient) -> None:
    # 1. STOP opt-out suppresses further AI replies
    s1 = client.post("/api/v1/chat/sessions", json={"language": "en"})
    cid1 = s1.json()["conversation_id"]

    stop1 = client.post(f"/api/v1/chat/sessions/{cid1}/messages", json={"content": "STOP"})
    assert stop1.status_code == 200
    assert stop1.json()["decision"]["state"] == "OPTED_OUT"
    assert stop1.json()["ai_message"] is not None

    after_stop = client.post(f"/api/v1/chat/sessions/{cid1}/messages", json={"content": "Deliver tomorrow morning"})
    assert after_stop.status_code == 200
    assert after_stop.json()["decision"]["state"] == "OPTED_OUT"
    assert after_stop.json()["ai_message"] is None

    # 2. Human takeover pauses AI replies in customer chat
    s2 = client.post("/api/v1/chat/sessions", json={"language": "en"})
    cid2 = s2.json()["conversation_id"]
    take = client.post(
        f"/api/v1/conversations/{cid2}/takeover",
        json={"note": "agent handling"},
        headers={"X-Ops-Token": "dev-ops-agent-token", "X-Ops-User": "fatima"},
    )
    assert take.status_code == 200

    blocked = client.post(f"/api/v1/chat/sessions/{cid2}/messages", json={"content": "Hello?"})
    assert blocked.status_code == 200
    assert blocked.json()["decision"]["blocked_by_human_takeover"] is True
    assert blocked.json()["ai_message"] is None
