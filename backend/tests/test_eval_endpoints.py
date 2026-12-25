import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker

import app.api.routes_eval as routes_eval
from app.config import Settings, get_settings
from app.core.time_utils import ist_today
from app.db.models import TMSActionLog
from app.db.session import create_db_engine, get_db
from app.main import create_app
from app.tms.client import TMSClient
from app.tms.schemas import TMSSandboxNdrCreateRequest


def _build_client_with_eval_flag(migrated_db_url: str, monkeypatch: pytest.MonkeyPatch, enabled: bool) -> TestClient:
    monkeypatch.setenv("ENABLE_EVAL_ENDPOINTS", "true" if enabled else "false")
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
    return TestClient(app)


def _sample_ndr_json(awb: str, ndr_id: str, reason_code: str = "CUSTOMER_NOT_REACHABLE", lang: str | None = "en") -> dict:
    return {
        "ndr_id": ndr_id,
        "awb": awb,
        "brand": "boAt",
        "reason_code": reason_code,
        "courier_remark": "Phone switched off",
        "attempt_no": 1,
        "attempted_at": "2026-12-25T10:00:00Z",
        "payment_mode": "COD",
        "cod_amount": 799,
        "customer": {"name": "Eval User", "phone": "9876543210", "preferred_language": lang},
        "address": {"line1": "108, Civil Lines", "city": "Bengaluru", "pincode": "560038"},
        "items": [{"sku": "SKU1", "name": "Earbuds", "qty": 1}],
    }


def test_eval_endpoints_inaccessible_when_disabled(migrated_db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with _build_client_with_eval_flag(migrated_db_url, monkeypatch, enabled=False) as c:
        r1 = c.post("/api/eval/conversations", json={"awb": "DLV1", "tms_api_key": "k"})
        r2 = c.post("/api/eval/conversations/abc/messages", json={"text": "hello"})
        assert r1.status_code == 404
        assert r2.status_code == 404


def test_eval_endpoints_timeout_reconciliation_and_exact_contract(
    migrated_db_url: str,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d_valid = ist_today() + timedelta(days=1)
    if d_valid.weekday() == 6:
        d_valid += timedelta(days=1)
    phrase = "Deliver tomorrow evening" if (ist_today() + timedelta(days=1)).weekday() != 6 else "Deliver day after tomorrow evening"

    # Case A: TMS commits reattempt, then loses HTTP response -> reconciled via GET /v1/shipments/{awb}
    reattempt_attempts = 0
    committed = False

    def handler_reconciled(req: httpx.Request) -> httpx.Response:
        nonlocal reattempt_attempts, committed
        if req.url.path == "/v1/ndr":
            return httpx.Response(
                200,
                json={"data": [_sample_ndr_json("AWB_REC1", "NDR_REC1")], "page": 1, "per_page": 10, "total": 1, "next_page": None},
            )
        if req.url.path == "/v1/shipments/AWB_REC1/reattempt":
            reattempt_attempts += 1
            committed = True
            raise httpx.ReadTimeout("lost HTTP response after commit")
        if req.url.path == "/v1/shipments/AWB_REC1":
            return httpx.Response(
                200,
                json={
                    "awb": "AWB_REC1",
                    "brand": "boAt",
                    "status": "REATTEMPT_SCHEDULED" if committed else "NDR",
                    "payment_mode": "COD",
                    "cod_amount": 799,
                    "address": {"line1": "108, Civil Lines", "city": "Bengaluru", "pincode": "560038"},
                    "next_attempt": {"date": d_valid.isoformat(), "slot": "evening"} if committed else None,
                    "opted_out": False,
                    "timeline": [],
                },
            )
        raise AssertionError(f"Unexpected path: {req.url.path}")

    def _mock_builder(api_key: str, settings: Settings) -> TMSClient:
        return TMSClient(
            settings=settings.model_copy(update={"tms_api_key": SecretStr(api_key)}),
            http_client=httpx.Client(base_url="https://tms.mock.eval", transport=httpx.MockTransport(handler_reconciled)),
            max_retries=1,
            base_backoff_seconds=0.01,
        )

    monkeypatch.setattr(routes_eval, "build_eval_tms_client", _mock_builder)

    with _build_client_with_eval_flag(migrated_db_url, monkeypatch, enabled=True) as c:
        r_start = c.post("/api/eval/conversations", json={"awb": "AWB_REC1", "tms_api_key": "eval_key_1"})
        assert r_start.status_code == 200
        start_body = r_start.json()
        assert set(start_body.keys()) == {"conversation_id", "messages"}
        assert len(start_body["messages"]) == 1 and set(start_body["messages"][0].keys()) == {"text"}
        cid = start_body["conversation_id"]

        r_t1 = c.post(f"/api/eval/conversations/{cid}/messages", json={"text": phrase})
        assert r_t1.status_code == 200
        assert set(r_t1.json().keys()) == {"messages"}

        r_t2 = c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Yes, correct"})
        assert r_t2.status_code == 200
        assert "confirmed" in r_t2.json()["messages"][0]["text"].lower()

        # Reconciled cleanly with single TMSActionLog
        logs = db_session.query(TMSActionLog).filter_by(ndr_id="NDR_REC1").all()
        assert len(logs) == 1
        assert logs[0].status == "SUCCEEDED_RECONCILED"


def test_eval_endpoints_live_tms_sandbox(migrated_db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    get_settings.cache_clear()
    base_settings = get_settings()
    real_key = base_settings.tms_api_key.get_secret_value().strip()
    if not real_key:
        pytest.skip("TMS_API_KEY not configured in .env; skipping live /api/eval sandbox test.")

    # Create a real fresh NDR on the live TMS sandbox
    with TMSClient(settings=base_settings, max_retries=5) as tms:
        fresh = tms.create_sandbox_ndr(
            TMSSandboxNdrCreateRequest(reason_code="CUSTOMER_NOT_REACHABLE", language="en", customer_name="Official Eval")
        )

    phrase = "Deliver tomorrow evening please" if (ist_today() + timedelta(days=1)).weekday() != 6 else "Deliver day after tomorrow evening please"

    with _build_client_with_eval_flag(migrated_db_url, monkeypatch, enabled=True) as c:
        r0 = c.post("/api/eval/conversations", json={"awb": fresh.awb, "tms_api_key": real_key})
        assert r0.status_code == 200
        cid = r0.json()["conversation_id"]
        assert len(r0.json()["messages"]) == 1

        r1 = c.post(f"/api/eval/conversations/{cid}/messages", json={"text": phrase})
        assert r1.status_code == 200
        assert len(r1.json()["messages"]) == 1

        r2 = c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Yes, correct"})
        assert r2.status_code == 200
        assert len(r2.json()["messages"]) == 1

    # Verify directly on the live TMS sandbox that the reattempt was actually recorded
    with TMSClient(settings=base_settings, max_retries=5) as tms:
        ship = tms.get_shipment(fresh.awb)
        assert ship.status == "REATTEMPT_SCHEDULED"
        assert ship.next_attempt is not None
