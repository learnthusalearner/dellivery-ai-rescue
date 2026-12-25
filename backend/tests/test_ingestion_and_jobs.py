import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.routes_webhooks import get_tms_client
from app.config import Settings
from app.core.time_utils import ensure_utc, utc_now
from app.db.models import (
    BackgroundJob,
    Conversation,
    ConversationMessage,
    CustomerConsent,
    NDREvent,
    PollingCheckpoint,
    Shipment,
)
from app.ingestion.poller import IncrementalNDRPoller
from app.ingestion.service import ingest_ndr_event
from app.jobs.worker import BackgroundJobProcessor, enqueue_job
from app.messaging.base import DeliveryResult, UnconfiguredProductionMessagingProvider
from app.messaging.dev_simulator import DevSimulatorMessagingProvider
from app.security.pii import hash_phone
from app.tms.client import TMSClient, TMSServerError
from app.tms.rate_limiter import SlidingWindowRateLimiter
from app.tms.schemas import TMSNdrEvent


def _ndr_dict(ndr_id: str, awb: str, *, phone: str = "9876543210", attempted_at: str = "2026-12-25T10:00:00Z") -> dict:
    return {
        "ndr_id": ndr_id,
        "awb": awb,
        "brand": "Wakefit",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "courier_remark": "Phone switched off",
        "attempt_no": 1,
        "attempted_at": attempted_at,
        "payment_mode": "COD",
        "cod_amount": 599,
        "customer": {"name": "Kavya Sharma", "phone": phone, "preferred_language": None},
        "address": {"line1": "108, Civil Lines", "city": "Chennai", "pincode": "600020"},
        "items": [{"sku": "SKU1", "name": "Pillow", "qty": 1}],
    }


def _settings(messaging_provider: str = "simulator") -> Settings:
    return Settings(
        app_env="test",
        tms_api_key="tms_phase5_test_key",  # type: ignore[arg-type]
        tms_base_url="https://tms.mock.local",
        tms_rate_limit_per_min=30,
        messaging_provider=messaging_provider,
    )


def test_empty_dataset_and_contact_deadline_calculation(db_session: Session) -> None:
    def empty_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [], "page": 1, "per_page": 50, "total": 0, "next_page": None})

    tms = TMSClient(
        settings=_settings(),
        http_client=httpx.Client(base_url="https://tms.mock.local", transport=httpx.MockTransport(empty_handler)),
    )
    poller = IncrementalNDRPoller(tms, status="open", per_page=50, settings=_settings())
    summary = poller.poll(db_session)
    assert summary.seen == 0
    assert summary.ingested == 0
    assert summary.completed_cycle is True
    assert summary.next_page == 1

    # Verify 30-minute contact deadline + city language fallback (Chennai -> ta)
    ev = TMSNdrEvent.model_validate(_ndr_dict("NDRSLA001", "AWBSLA001", attempted_at="2026-12-25T10:15:00Z"))
    res = ingest_ndr_event(db_session, ev, source="poll", settings=_settings())
    assert res.ingested is True
    assert res.processing_status == "QUEUED"
    assert res.conversation_id is not None
    assert res.outreach_job_id is not None

    ndr = db_session.get(NDREvent, "NDRSLA001")
    assert ndr is not None
    expected_deadline = datetime(2026, 12, 25, 10, 45, 0, tzinfo=timezone.utc)
    assert ensure_utc(ndr.sla_due_at) == expected_deadline

    conv = db_session.get(Conversation, res.conversation_id)
    assert conv is not None
    assert conv.active_language == "ta"


def test_polling_recovery_after_mid_cycle_tms_outage(db_session: Session) -> None:
    requested_pages: list[int] = []
    outage_active = True

    def handler(req: httpx.Request) -> httpx.Response:
        page = int(req.url.params.get("page", "1"))
        requested_pages.append(page)
        if page == 1:
            return httpx.Response(
                200,
                json={"data": [_ndr_dict("NDRP1", "AWBP1")], "page": 1, "per_page": 1, "total": 2, "next_page": 2},
            )
        if page == 2 and outage_active:
            return httpx.Response(503, json={"error": "tms_down"})
        return httpx.Response(
            200,
            json={"data": [_ndr_dict("NDRP2", "AWBP2")], "page": 2, "per_page": 1, "total": 2, "next_page": None},
        )

    tms = TMSClient(
        settings=_settings(),
        http_client=httpx.Client(base_url="https://tms.mock.local", transport=httpx.MockTransport(handler)),
        max_retries=1,
        base_backoff_seconds=0.01,
    )
    poller = IncrementalNDRPoller(tms, status="open", per_page=1, settings=_settings())

    # First run: page 1 succeeds, page 2 fails with 503 outage -> checkpoint saved at next_page=2
    with pytest.raises(TMSServerError):
        poller.poll(db_session)

    cp = db_session.get(PollingCheckpoint, "ndr_open")
    assert cp is not None
    assert cp.next_page == 2
    assert cp.status == "ERROR"
    assert cp.consecutive_failures == 1
    assert db_session.query(NDREvent).count() == 1

    # Recovery after outage clears: resumes directly from page 2 (does NOT re-fetch page 1)
    requested_pages.clear()
    outage_active = False
    summary = poller.poll(db_session)
    assert requested_pages == [2]
    assert summary.completed_cycle is True
    assert summary.ingested == 1
    assert db_session.query(NDREvent).count() == 2

    db_session.refresh(cp)
    assert cp.next_page == 1
    assert cp.status == "IDLE"
    assert cp.consecutive_failures == 0
    assert cp.last_success_at is not None


def test_webhook_and_polling_never_create_duplicate_workflows(client: TestClient, db_session: Session) -> None:
    ndr_json = _ndr_dict("NDRDUPWH1", "AWBDUPWH1")

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [ndr_json], "page": 1, "per_page": 50, "total": 1, "next_page": None})

    tms = TMSClient(
        settings=_settings(),
        http_client=httpx.Client(base_url="https://tms.mock.local", transport=httpx.MockTransport(handler)),
    )
    client.app.dependency_overrides[get_tms_client] = lambda: tms  # type: ignore[union-attr]

    # 1. Webhook arrives first
    r1 = client.post("/api/v1/webhooks/tms", json={"event": "ndr.created", "data": ndr_json})
    assert r1.status_code == 202
    assert r1.json()["ingested"] is True

    # 2. Duplicate webhook arrives
    r2 = client.post("/api/v1/webhooks/tms", json={"event": "ndr.created", "data": ndr_json})
    assert r2.status_code == 202
    assert r2.json()["duplicate"] is True

    # 3. Poller subsequently sees the same NDR
    poller = IncrementalNDRPoller(tms, status="open", per_page=50, settings=_settings())
    poll_summary = poller.poll(db_session)
    assert poll_summary.ingested == 0
    assert poll_summary.duplicates == 1

    # Exactly 1 shipment, 1 NDR, 1 conversation, and 1 outreach job exist
    assert db_session.query(Shipment).filter_by(awb="AWBDUPWH1").count() == 1
    assert db_session.query(NDREvent).filter_by(ndr_id="NDRDUPWH1").count() == 1
    assert db_session.query(Conversation).filter_by(ndr_id="NDRDUPWH1").count() == 1
    assert db_session.query(BackgroundJob).filter_by(dedupe_key="outreach:NDRDUPWH1").count() == 1


def test_rate_limiter_enforces_window_and_cooldown() -> None:
    limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=0.15)
    t0 = time.monotonic()
    assert limiter.acquire() == 0.0
    assert limiter.acquire() == 0.0
    waited = limiter.acquire()
    assert waited > 0.05
    assert (time.monotonic() - t0) >= 0.14

    limiter.apply_cooldown(0.1)
    waited_cd = limiter.acquire()
    assert waited_cd >= 0.08


def test_worker_honest_messaging_opt_out_and_restart_recovery(db_session: Session) -> None:
    cfg = _settings()

    # 1. Opted-out customer gets SUPPRESSED_OPT_OUT and 0 outreach jobs
    opt_hash = hash_phone("9111111111", cfg.pii_hash_salt.get_secret_value())
    db_session.add(CustomerConsent(phone_hash=opt_hash, status="OPTED_OUT", opt_out_reason="STOP"))
    db_session.commit()

    ev_opt = TMSNdrEvent.model_validate(_ndr_dict("NDROPT1", "AWBOPT1", phone="9111111111"))
    res_opt = ingest_ndr_event(db_session, ev_opt, source="poll", settings=cfg)
    assert res_opt.processing_status == "SUPPRESSED_OPT_OUT"
    assert res_opt.outreach_job_id is None

    # 2. Unconfigured production provider NEVER claims customer was contacted
    ev_prod = TMSNdrEvent.model_validate(_ndr_dict("NDRPROD1", "AWBPROD1", phone="9222222222"))
    res_prod = ingest_ndr_event(db_session, ev_prod, source="poll", settings=cfg)
    prod_worker = BackgroundJobProcessor(
        messaging_provider=UnconfiguredProductionMessagingProvider(),
        settings=cfg,
    )
    assert prod_worker.drain_due_jobs(db_session) == 1
    conv_prod = db_session.get(Conversation, res_prod.conversation_id)
    assert conv_prod is not None
    assert conv_prod.state == "OUTREACH_PENDING_PROVIDER"
    assert conv_prod.first_outbound_at is None

    # 3. Dev simulator refuses production env and marks OUTREACH_SIMULATED (not OUTREACH_SENT)
    with pytest.raises(RuntimeError):
        DevSimulatorMessagingProvider(app_env="production")

    sim_provider = DevSimulatorMessagingProvider(app_env="test")
    ev_sim = TMSNdrEvent.model_validate(_ndr_dict("NDRSIM1", "AWBSIM1", phone="9333333333"))
    res_sim = ingest_ndr_event(db_session, ev_sim, source="poll", settings=cfg)
    sim_worker = BackgroundJobProcessor(messaging_provider=sim_provider, settings=cfg)
    assert sim_worker.drain_due_jobs(db_session) == 1
    conv_sim = db_session.get(Conversation, res_sim.conversation_id)
    assert conv_sim is not None
    assert conv_sim.state == "OUTREACH_SIMULATED"
    assert conv_sim.first_outbound_at is None
    assert len(sim_provider.sent_messages) == 1
    assert db_session.query(ConversationMessage).filter_by(conversation_id=conv_sim.id).count() == 1

    # 4. Real confirmed provider marks OUTREACH_SENT and sets first_outbound_at
    class _ConfirmedProvider:
        provider_name = "mock_bsp"
        is_production_channel = True

        def send_message(self, **_kw) -> DeliveryResult:
            return DeliveryResult(
                status="DELIVERED",
                provider_name="mock_bsp",
                confirmed_delivery=True,
                provider_msg_id="wamid-123",
            )

    ev_real = TMSNdrEvent.model_validate(_ndr_dict("NDRREAL1", "AWBREAL1", phone="9444444444"))
    res_real = ingest_ndr_event(db_session, ev_real, source="poll", settings=cfg)

    # Simulate unclean crash: mark job RUNNING with expired lease
    job = db_session.get(BackgroundJob, res_real.outreach_job_id)
    assert job is not None
    job.status = "RUNNING"
    job.locked_until = utc_now() - timedelta(seconds=10)
    db_session.commit()

    real_worker = BackgroundJobProcessor(messaging_provider=_ConfirmedProvider(), settings=cfg)
    assert real_worker.drain_due_jobs(db_session) == 1
    conv_real = db_session.get(Conversation, res_real.conversation_id)
    assert conv_real is not None
    assert conv_real.state == "OUTREACH_SENT"
    assert conv_real.first_outbound_at is not None


def test_background_poll_job_retries_on_tms_outage(db_session: Session) -> None:
    def failing_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "outage"})

    tms = TMSClient(
        settings=_settings(),
        http_client=httpx.Client(base_url="https://tms.mock.local", transport=httpx.MockTransport(failing_handler)),
        max_retries=0,
    )
    job = enqueue_job(
        db_session,
        job_type="POLL_NDR_FEED",
        dedupe_key="poll:outage_test",
        payload={"status": "open", "per_page": 50},
        max_attempts=2,
    )
    assert job is not None

    worker = BackgroundJobProcessor(tms_client=tms, settings=_settings())
    processed = worker.process_next_job(db_session)
    assert processed is not None
    assert processed.status == "RETRY"
    assert processed.attempts == 1
    assert processed.last_error is not None and "TMSServerError" in processed.last_error
