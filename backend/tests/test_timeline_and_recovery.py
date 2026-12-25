from datetime import timedelta

import httpx
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import Settings
from app.conversations.takeover import resume_ai_control, takeover_conversation
from app.core.time_utils import ist_today
from app.db.models import Conversation, ShipmentTimelineEvent, TMSActionLog
from app.decision.engine import DeterministicResolutionEngine
from app.decision.executor import TMSActionExecutor
from app.ingestion.service import ingest_ndr_event
from app.nlu.engine import ConversationContext, MultilingualConversationEngine
from app.timeline.service import append_shipment_timeline_event
from app.tms.client import TMSClient
from app.tms.schemas import TMSNdrEvent


def _valid_date_str() -> str:
    d = ist_today() + timedelta(days=1)
    if d.weekday() == 6:
        d += timedelta(days=1)
    return d.isoformat()


def _seed(db: Session, ndr_id: str, awb: str, phone: str = "9876543210") -> Conversation:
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
            "cod_amount": 699,
            "customer": {"name": "Timeline User", "phone": phone, "preferred_language": "en"},
            "address": {"line1": "Flat 302, Shanti Apartments", "city": "Bengaluru", "pincode": "560038"},
            "items": [{"sku": "SKU1", "name": "Earbuds", "qty": 1}],
        }
    )
    ing = ingest_ndr_event(db, ev, source="poll", settings=Settings(app_env="test"))
    conv = db.get(Conversation, ing.conversation_id)
    assert conv is not None
    conv.state = "OUTREACH_SENT"
    db.commit()
    return conv


def _tms(handler) -> TMSClient:
    return TMSClient(
        settings=Settings(app_env="test", tms_api_key="tms_tl_key", tms_base_url="https://tms.tl.local"),  # type: ignore[arg-type]
        http_client=httpx.Client(base_url="https://tms.tl.local", transport=httpx.MockTransport(handler)),
        max_retries=0,  # fail fast on timeout so we test executor reconciliation deterministically
        base_backoff_seconds=0.01,
    )


def test_lost_response_after_commit_reconciles_via_timeline_without_duplicate(db_session: Session) -> None:
    d_str = _valid_date_str()
    post_count = 0
    get_available = False

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal post_count
        if req.method == "POST" and req.url.path.endswith("/reattempt"):
            post_count += 1
            # Server commits the write, then HTTP response is lost!
            raise httpx.ReadTimeout("connection dropped after server commit")
        if req.method == "GET" and req.url.path == "/v1/shipments/AWB_REC_TL":
            if not get_available:
                return httpx.Response(503, json={"error": "temporary_unavailable"})
            return httpx.Response(
                200,
                json={
                    "awb": "AWB_REC_TL",
                    "brand": "boAt",
                    "status": "REATTEMPT_SCHEDULED",
                    "payment_mode": "COD",
                    "cod_amount": 699,
                    "address": {"line1": "Flat 302, Shanti Apartments", "city": "Bengaluru", "pincode": "560038"},
                    "next_attempt": {"date": d_str, "slot": "evening"},
                    "opted_out": False,
                    "timeline": [
                        {"at": "2026-12-25T10:10:00Z", "event": "REATTEMPT_SCHEDULED", "detail": f"{d_str} evening"}
                    ],
                },
            )
        raise AssertionError(f"Unexpected {req.method} {req.url.path}")

    conv = _seed(db_session, "NDR_REC_TL", "AWB_REC_TL")
    executor = TMSActionExecutor(_tms(handler))
    payload = {"date": d_str, "slot": "evening", "note": "lost response test"}

    # 1. Initial attempt times out AND immediate GET is 503 -> UNKNOWN_TIMEOUT
    r1 = executor.execute_action(
        db_session, ndr_id="NDR_REC_TL", awb="AWB_REC_TL", conversation_id=conv.id, action_type="reattempt", payload=payload
    )
    assert r1.status == "UNKNOWN_TIMEOUT"
    assert r1.tms_action_id is not None
    orig_key = r1.idempotency_key
    assert post_count == 1

    # 2. Recovery runs once GET /v1/shipments/{awb} is reachable -> reconciles WITHOUT resending POST!
    get_available = True
    r2 = executor.recover_uncertain_action(db_session, action_log_id=r1.tms_action_id, original_payload=payload)
    assert r2.status == "SUCCEEDED"
    assert r2.idempotency_key == orig_key
    assert post_count == 1  # Zero duplicate POSTs!

    # Single TMSActionLog row, now SUCCEEDED_RECONCILED
    logs = db_session.query(TMSActionLog).filter_by(ndr_id="NDR_REC_TL").all()
    assert len(logs) == 1
    assert logs[0].status == "SUCCEEDED_RECONCILED"
    assert logs[0].idempotency_key == orig_key

    # Append-only timeline captured ATTEMPT -> TIMEOUT_UNCERTAIN -> RECONCILED -> FINAL_STATUS
    ev_types = [
        e.event_type
        for e in db_session.query(ShipmentTimelineEvent)
        .filter_by(awb="AWB_REC_TL")
        .order_by(ShipmentTimelineEvent.created_at.asc())
        .all()
    ]
    assert "TMS_WRITE_ATTEMPT" in ev_types
    assert "TMS_WRITE_TIMEOUT_UNCERTAIN" in ev_types
    assert "TMS_WRITE_RECONCILED" in ev_types
    assert "SHIPMENT_FINAL_STATUS" in ev_types


def test_uncertain_timeout_not_committed_retries_safely_with_same_key(db_session: Session) -> None:
    d_str = _valid_date_str()
    seen_keys: list[str | None] = []
    attempt = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal attempt
        if req.method == "POST" and req.url.path.endswith("/reattempt"):
            attempt += 1
            seen_keys.append(req.headers.get("Idempotency-Key"))
            if attempt == 1:
                raise httpx.ReadTimeout("timeout before server commit")
            return httpx.Response(
                200,
                json={
                    "awb": "AWB_SAFE_RETRY",
                    "status": "REATTEMPT_SCHEDULED",
                    "next_attempt": {"date": d_str, "slot": "morning"},
                    "address": {"line1": "12, MG Road", "city": "Bengaluru", "pincode": "560038"},
                    "payment_mode": "COD",
                    "payment_link": None,
                    "opted_out": False,
                },
            )
        if req.method == "GET" and req.url.path == "/v1/shipments/AWB_SAFE_RETRY":
            # Server confirms write was NOT applied yet
            return httpx.Response(
                200,
                json={
                    "awb": "AWB_SAFE_RETRY",
                    "brand": "boAt",
                    "status": "NDR",
                    "payment_mode": "COD",
                    "cod_amount": 699,
                    "address": {"line1": "12, MG Road", "city": "Bengaluru", "pincode": "560038"},
                    "next_attempt": None,
                    "opted_out": False,
                    "timeline": [],
                },
            )
        raise AssertionError(f"Unexpected {req.method} {req.url.path}")

    conv = _seed(db_session, "NDR_SAFE_RETRY", "AWB_SAFE_RETRY", phone="9876543211")
    executor = TMSActionExecutor(_tms(handler))
    payload = {"date": d_str, "slot": "morning", "note": "safe retry"}

    r1 = executor.execute_action(
        db_session, ndr_id="NDR_SAFE_RETRY", awb="AWB_SAFE_RETRY", conversation_id=conv.id, action_type="reattempt", payload=payload
    )
    assert r1.status == "UNKNOWN_TIMEOUT"
    assert r1.tms_action_id is not None

    r2 = executor.recover_uncertain_action(db_session, action_log_id=r1.tms_action_id, original_payload=payload)
    assert r2.status == "SUCCEEDED"
    assert len(seen_keys) == 2
    assert seen_keys[0] == seen_keys[1] == r1.idempotency_key
    assert db_session.query(TMSActionLog).filter_by(ndr_id="NDR_SAFE_RETRY").count() == 1


def test_full_shipment_timeline_endpoint_and_pii_redaction(client: TestClient, db_session: Session) -> None:
    d_str = _valid_date_str()
    conv = _seed(db_session, "NDR_TL_API", "AWB_TL_API", phone="9876543210")

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "awb": "AWB_TL_API",
                "status": "REATTEMPT_SCHEDULED",
                "next_attempt": {"date": d_str, "slot": "evening"},
                "address": {"line1": "Flat 302, Shanti Apartments", "city": "Bengaluru", "pincode": "560038"},
                "payment_mode": "COD",
                "payment_link": None,
                "opted_out": False,
            },
        )

    # Record takeover + handback + intent + proposal + message containing PII -> all scrubbed!
    takeover_conversation(db_session, conversation_id=conv.id, agent_id="fatima", reason="check")
    resume_ai_control(db_session, conversation_id=conv.id, agent_id="fatima", note="done")
    append_shipment_timeline_event(
        db_session,
        awb="AWB_TL_API",
        ndr_id="NDR_TL_API",
        conversation_id=conv.id,
        event_type="CUSTOMER_MESSAGE",
        actor_type="customer",
        payload={"text": "Call 9876543210 at Flat 302, Shanti Apartments, Sector 21"},
    )
    db_session.commit()

    nlu = MultilingualConversationEngine()
    engine = DeterministicResolutionEngine(_tms(handler))
    ctx = ConversationContext()
    phrase = "Deliver tomorrow evening" if (ist_today() + timedelta(days=1)).weekday() != 6 else "Deliver day after tomorrow evening"
    engine.process_nlu_result(db_session, conv.id, nlu.analyze_turn(phrase, ctx))
    engine.process_nlu_result(db_session, conv.id, nlu.analyze_turn("Yes, correct", ctx))

    # Endpoint requires Ops auth
    assert client.get("/api/v1/shipments/AWB_TL_API/timeline").status_code == 401
    r = client.get("/api/v1/shipments/AWB_TL_API/timeline", headers={"X-Ops-Token": "dev-ops-viewer-token"})
    assert r.status_code == 200
    body = r.json()
    ev_types = {e["event_type"] for e in body["events"]}
    assert {"HUMAN_TAKEOVER", "HUMAN_HANDBACK", "CUSTOMER_MESSAGE", "INTENT_DETECTED", "RESOLUTION_PROPOSED", "TMS_WRITE_ATTEMPT", "TMS_WRITE_SUCCEEDED", "SHIPMENT_FINAL_STATUS"}.issubset(ev_types)
    # Zero PII in timeline response!
    assert "9876543210" not in r.text
    assert "Shanti Apartments" not in r.text
