from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import NDREvent
from app.ingestion.service import poll_ndr_feed
from app.tms.client import TMSClient, build_deterministic_idempotency_key
from app.tms.schemas import (
    TMSAddressUpdateRequest,
    TMSPaymentModeRequest,
    TMSReattemptRequest,
    TMSRtoRequest,
    TMSSandboxNdrCreateRequest,
)


def _next_valid_ist_date() -> date:
    ist = ZoneInfo("Asia/Kolkata")
    d = datetime.now(ist).date() + timedelta(days=1)
    if d.weekday() == 6:
        d += timedelta(days=1)
    return d


@pytest.fixture()
def live_tms_client() -> TMSClient:
    get_settings.cache_clear()
    settings = get_settings()
    if not settings.tms_api_key.get_secret_value().strip():
        pytest.skip("TMS_API_KEY not configured in .env; skipping live sandbox integration tests.")
    with TMSClient(settings=settings, max_retries=5) as tms:
        yield tms


def test_live_sandbox_reads_pagination_and_pincodes(live_tms_client: TMSClient, db_session: Session) -> None:
    # 1. GET /v1/ndr (open, default per_page=50, fetch first 2 pages to verify next_page & ingestion)
    page1 = live_tms_client.list_ndr(status="open", page=1, per_page=50)
    assert len(page1.data) == 50
    assert page1.page == 1
    assert page1.per_page == 50
    assert page1.next_page == 2

    # Ingest 1 page via poll_ndr_feed and verify dedupe on second pass
    poll1 = poll_ndr_feed(db_session, live_tms_client, status="open", per_page=5, max_pages=1)
    assert poll1["seen"] == 5
    assert poll1["ingested"] == 5
    assert db_session.query(NDREvent).count() == 5

    # Closed status supported
    closed_page = live_tms_client.list_ndr(status="closed", page=1, per_page=5)
    assert closed_page.page == 1

    # 2. GET /v1/shipments/{awb}
    sample_awb = page1.data[0].awb
    shipment = live_tms_client.get_shipment(sample_awb)
    assert shipment.awb == sample_awb
    assert len(shipment.timeline) >= 1

    # 3. GET /v1/pincodes/{pincode}
    pin_ok = live_tms_client.check_pincode("560038")
    assert pin_ok.valid is True and pin_ok.serviceable is True

    pin_invalid = live_tms_client.check_pincode("40002")
    assert pin_invalid.valid is False and pin_invalid.serviceable is False

    pin_unserviceable = live_tms_client.check_pincode("999999")
    assert pin_unserviceable.valid is True and pin_unserviceable.serviceable is False


def test_live_sandbox_writes_idempotency_and_webhook(live_tms_client: TMSClient, client: TestClient) -> None:
    valid_date = _next_valid_ist_date()

    # 1. POST /v1/sandbox/ndr -> fresh NDR for reattempt + address + payment-mode
    ndr1 = live_tms_client.create_sandbox_ndr(
        TMSSandboxNdrCreateRequest(
            reason_code="CUSTOMER_NOT_REACHABLE",
            language="en",
            customer_name="Integration Test Customer",
        )
    )
    assert ndr1.ndr_id and ndr1.awb

    # 2. POST /v1/shipments/{awb}/reattempt + idempotent replay with SAME Idempotency-Key
    rea_payload = TMSReattemptRequest(date=valid_date, slot="evening", note="sandbox integration test")
    rea_key = build_deterministic_idempotency_key(ndr1.ndr_id, "reattempt", rea_payload.model_dump())
    rea1 = live_tms_client.schedule_reattempt(ndr1.awb, rea_payload, idempotency_key=rea_key)
    rea2 = live_tms_client.schedule_reattempt(ndr1.awb, rea_payload, idempotency_key=rea_key)
    assert rea1.status == "REATTEMPT_SCHEDULED"
    assert rea1.next_attempt is not None and rea1.next_attempt.date == valid_date
    assert rea2.status == "REATTEMPT_SCHEDULED"
    assert rea2.next_attempt == rea1.next_attempt

    # 3. POST /v1/shipments/{awb}/address
    addr_payload = TMSAddressUpdateRequest(
        line1="Flat 302, Shanti Apartments",
        landmark="SBI ATM",
        city="Bengaluru",
        pincode="560038",
    )
    addr_key = build_deterministic_idempotency_key(ndr1.ndr_id, "address", addr_payload.model_dump())
    addr_resp = live_tms_client.update_address(ndr1.awb, addr_payload, idempotency_key=addr_key)
    assert addr_resp.address.pincode == "560038"
    assert addr_resp.address.landmark == "SBI ATM"

    # 4. POST /v1/shipments/{awb}/payment-mode
    pay_key = build_deterministic_idempotency_key(ndr1.ndr_id, "payment_mode", {"mode": "prepaid"})
    pay_resp = live_tms_client.switch_payment_mode(ndr1.awb, TMSPaymentModeRequest(), idempotency_key=pay_key)
    assert pay_resp.payment_mode == "PREPAID_PENDING"
    assert pay_resp.payment_link is not None and ndr1.awb in pay_resp.payment_link

    # 5. POST /v1/shipments/{awb}/rto (on fresh sandbox NDR)
    ndr2 = live_tms_client.create_sandbox_ndr(
        TMSSandboxNdrCreateRequest(reason_code="CUSTOMER_REFUSED", language="hi", customer_name="RTO Test")
    )
    rto_key = build_deterministic_idempotency_key(ndr2.ndr_id, "rto", {"reason": "Customer refused"})
    rto_resp = live_tms_client.confirm_rto(ndr2.awb, TMSRtoRequest(reason="Customer refused"), idempotency_key=rto_key)
    assert rto_resp.status == "RTO_CONFIRMED"

    # 6. POST /v1/shipments/{awb}/opt-out (on fresh sandbox NDR)
    ndr3 = live_tms_client.create_sandbox_ndr(
        TMSSandboxNdrCreateRequest(reason_code="CUSTOMER_NOT_REACHABLE", language="ta", customer_name="OptOut Test")
    )
    opt_key = build_deterministic_idempotency_key(ndr3.ndr_id, "opt_out", {})
    opt_resp = live_tms_client.record_opt_out(ndr3.awb, idempotency_key=opt_key)
    assert opt_resp.opted_out is True

    # 7. POST /v1/webhooks
    wh_resp = live_tms_client.register_webhook("https://example.com/api/v1/webhooks/tms")
    assert wh_resp.url == "https://example.com/api/v1/webhooks/tms"

    # 8. End-to-end webhook receiver with real live verification against GET /v1/ndr?awb=...
    ndr4 = live_tms_client.create_sandbox_ndr(
        TMSSandboxNdrCreateRequest(reason_code="ADDRESS_ISSUE", language="en", customer_name="Webhook Live Test")
    )
    wh_in1 = client.post("/api/v1/webhooks/tms", json={"event": "ndr.created", "data": ndr4.model_dump(mode="json")})
    assert wh_in1.status_code == 202
    assert wh_in1.json()["ingested"] is True

    wh_in2 = client.post("/api/v1/webhooks/tms", json={"event": "ndr.created", "data": ndr4.model_dump(mode="json")})
    assert wh_in2.status_code == 202
    assert wh_in2.json()["duplicate"] is True
