from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.routes_webhooks import get_tms_client
from app.config import Settings
from app.db.models import NDREvent
from app.ingestion.service import poll_ndr_feed
from app.tms.client import (
    TMSAmbiguousWriteTimeoutError,
    TMSClient,
    TMSValidationError,
    build_deterministic_idempotency_key,
)
from app.tms.rate_limiter import SlidingWindowRateLimiter
from app.tms.schemas import TMSReattemptRequest


def _sample_ndr(ndr_id: str = "NDRUNIT001", awb: str = "DLVUNIT001") -> dict:
    return {
        "ndr_id": ndr_id,
        "awb": awb,
        "brand": "boAt",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "courier_remark": "Phone switched off",
        "attempt_no": 1,
        "attempted_at": "2026-12-25T10:00:00Z",
        "payment_mode": "COD",
        "cod_amount": 649,
        "customer": {"name": "Test User", "phone": "9876543210", "preferred_language": "en"},
        "address": {"line1": "12, MG Road", "city": "Bengaluru", "pincode": "560038"},
        "items": [{"sku": "SKU1", "name": "Trimmer", "qty": 1}],
    }


def _next_valid_ist_date() -> date:
    ist = ZoneInfo("Asia/Kolkata")
    d = datetime.now(ist).date() + timedelta(days=1)
    if d.weekday() == 6:
        d += timedelta(days=1)
    return d


def _make_settings() -> Settings:
    return Settings(
        app_env="test",
        tms_api_key="tms_unit_secret_key",  # type: ignore[arg-type]
        tms_base_url="https://tms.mock.local",
        tms_rate_limit_per_min=30,
    )


def test_retry_on_429_and_5xx_reuses_identical_idempotency_key() -> None:
    seen_keys: list[str | None] = []
    seen_auth: list[str | None] = []
    calls = 0
    valid_date = _next_valid_ist_date()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen_keys.append(request.headers.get("Idempotency-Key"))
        seen_auth.append(request.headers.get("Authorization"))
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0.1"}, json={"error": "rate_limited"})
        if calls == 2:
            return httpx.Response(503, json={"error": "flaky"})
        return httpx.Response(
            200,
            json={
                "awb": "DLVUNIT001",
                "status": "REATTEMPT_SCHEDULED",
                "next_attempt": {"date": valid_date.isoformat(), "slot": "evening"},
                "address": {"line1": "12, MG Road", "city": "Bengaluru", "pincode": "560038"},
                "payment_mode": "COD",
                "payment_link": None,
                "opted_out": False,
            },
        )

    http_client = httpx.Client(base_url="https://tms.mock.local", transport=httpx.MockTransport(handler))
    tms = TMSClient(
        settings=_make_settings(),
        rate_limiter=SlidingWindowRateLimiter(max_requests=30, window_seconds=1.0),
        http_client=http_client,
        max_retries=3,
        base_backoff_seconds=0.05,
    )

    idem = build_deterministic_idempotency_key("NDRUNIT001", "reattempt", {"date": valid_date.isoformat(), "slot": "evening"})
    resp = tms.schedule_reattempt(
        "DLVUNIT001",
        TMSReattemptRequest(date=valid_date, slot="evening", note="unit"),
        idempotency_key=idem,
    )
    assert resp.status == "REATTEMPT_SCHEDULED"
    assert calls == 3
    assert seen_keys == [idem, idem, idem]
    assert seen_auth == ["Bearer tms_unit_secret_key"] * 3


def test_write_does_not_blindly_retry_4xx() -> None:
    calls = 0
    valid_date = _next_valid_ist_date()

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, json={"error": "bad_request"})

    http_client = httpx.Client(base_url="https://tms.mock.local", transport=httpx.MockTransport(handler))
    tms = TMSClient(settings=_make_settings(), http_client=http_client, max_retries=3, base_backoff_seconds=0.01)

    with pytest.raises(TMSValidationError):
        tms.schedule_reattempt(
            "DLVUNIT001",
            TMSReattemptRequest(date=valid_date, slot="morning"),
            idempotency_key="idem-400-test",
        )
    assert calls == 1


def test_write_timeout_raises_ambiguous_error_with_same_idempotency_key() -> None:
    seen_keys: list[str | None] = []
    valid_date = _next_valid_ist_date()

    def handler(request: httpx.Request) -> httpx.Response:
        seen_keys.append(request.headers.get("Idempotency-Key"))
        raise httpx.ReadTimeout("simulated timeout")

    http_client = httpx.Client(base_url="https://tms.mock.local", transport=httpx.MockTransport(handler))
    tms = TMSClient(settings=_make_settings(), http_client=http_client, max_retries=2, base_backoff_seconds=0.01)

    with pytest.raises(TMSAmbiguousWriteTimeoutError) as exc_info:
        tms.schedule_reattempt(
            "DLVUNIT001",
            TMSReattemptRequest(date=valid_date, slot="afternoon"),
            idempotency_key="idem-timeout-1",
        )
    assert exc_info.value.idempotency_key == "idem-timeout-1"
    assert seen_keys == ["idem-timeout-1", "idem-timeout-1", "idem-timeout-1"]


def test_pagination_follows_next_page_and_deduplicates(db_session: Session) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        if page == 1:
            return httpx.Response(
                200,
                json={
                    "data": [_sample_ndr("NDR1", "AWB1"), _sample_ndr("NDR2", "AWB2")],
                    "page": 1,
                    "per_page": 2,
                    "total": 3,
                    "next_page": 2,
                },
            )
        return httpx.Response(
            200,
            json={
                # NDR2 intentionally duplicated across page boundary
                "data": [_sample_ndr("NDR2", "AWB2"), _sample_ndr("NDR3", "AWB3")],
                "page": 2,
                "per_page": 2,
                "total": 3,
                "next_page": None,
            },
        )

    http_client = httpx.Client(base_url="https://tms.mock.local", transport=httpx.MockTransport(handler))
    tms = TMSClient(settings=_make_settings(), http_client=http_client)

    summary1 = poll_ndr_feed(db_session, tms, status="open", per_page=2)
    assert summary1 == {"seen": 3, "ingested": 3, "duplicates": 0}
    assert db_session.query(NDREvent).count() == 3

    # Second poll must detect all 3 as duplicates
    summary2 = poll_ndr_feed(db_session, tms, status="open", per_page=2)
    assert summary2 == {"seen": 3, "ingested": 0, "duplicates": 3}
    assert db_session.query(NDREvent).count() == 3


def test_webhook_receiver_verifies_and_deduplicates(client: TestClient) -> None:
    valid_ndr = _sample_ndr("NDRWH001", "AWBWH001")

    def handler(request: httpx.Request) -> httpx.Response:
        awb = request.url.params.get("awb")
        if awb == "AWBWH001":
            return httpx.Response(
                200,
                json={"data": [valid_ndr], "page": 1, "per_page": 10, "total": 1, "next_page": None},
            )
        return httpx.Response(
            200,
            json={"data": [], "page": 1, "per_page": 10, "total": 0, "next_page": None},
        )

    http_client = httpx.Client(base_url="https://tms.mock.local", transport=httpx.MockTransport(handler))
    mock_tms = TMSClient(settings=_make_settings(), http_client=http_client)
    client.app.dependency_overrides[get_tms_client] = lambda: mock_tms  # type: ignore[union-attr]

    # 1. Valid verified webhook
    r1 = client.post("/api/v1/webhooks/tms", json={"event": "ndr.created", "data": valid_ndr})
    assert r1.status_code == 202
    assert r1.json()["ingested"] is True
    assert r1.json()["duplicate"] is False

    # 2. Duplicate delivery
    r2 = client.post("/api/v1/webhooks/tms", json={"event": "ndr.created", "data": valid_ndr})
    assert r2.status_code == 202
    assert r2.json()["ingested"] is False
    assert r2.json()["duplicate"] is True

    # 3. Spoofed / unverified webhook rejected
    spoof = _sample_ndr("NDRFAKE999", "AWBFAKE999")
    r3 = client.post("/api/v1/webhooks/tms", json={"event": "ndr.created", "data": spoof})
    assert r3.status_code == 422
