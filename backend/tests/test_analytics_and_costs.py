from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.analytics.service import compute_analytics_summary, record_cost_event, record_llm_cost
from app.config import Settings
from app.db.models import Conversation, NDREvent, Shipment, TMSActionLog
from app.security.pii import PIIVault, hash_phone


def _add_case(
    db: Session,
    *,
    ndr_id: str,
    awb: str,
    brand: str,
    attempt_no: int,
    attempted_at: datetime,
    shipment_status: str,
    conv_state: str,
    contacted: bool,
    resolved_minutes: int | None,
    action_type: str | None = None,
) -> Conversation:
    vault = PIIVault("", app_env="test")
    db.add(
        Shipment(
            awb=awb,
            brand=brand,
            payment_mode="COD",
            cod_amount=699,
            current_status=shipment_status,
            customer_name="Analytics Customer",
            phone_hash=hash_phone(f"90000{ndr_id[-5:]}", "salt"),
            phone_encrypted=vault.encrypt("9876543210"),
            address_encrypted=vault.encrypt("12, MG Road"),
            city="Bengaluru",
            pincode="560038",
            items_json=[{"sku": "SKU1", "name": "Item", "qty": 1}],
        )
    )
    db.add(
        NDREvent(
            ndr_id=ndr_id,
            awb=awb,
            reason_code="CUSTOMER_NOT_REACHABLE",
            courier_remark="Test",
            attempt_no=attempt_no,
            attempted_at=attempted_at,
            sla_due_at=attempted_at + timedelta(minutes=30),
        )
    )
    conv = Conversation(
        ndr_id=ndr_id,
        awb=awb,
        state=conv_state,
        first_outbound_at=(attempted_at + timedelta(minutes=5)) if contacted else None,
        resolved_at=(attempted_at + timedelta(minutes=resolved_minutes)) if resolved_minutes is not None else None,
    )
    db.add(conv)
    db.flush()

    if action_type is not None:
        db.add(
            TMSActionLog(
                ndr_id=ndr_id,
                awb=awb,
                conversation_id=conv.id,
                action_type=action_type,
                idempotency_key=f"idem-{ndr_id}-{action_type}",
                request_payload_redacted={},
                status="SUCCEEDED",
                attempt_count=1,
            )
        )
    db.commit()
    return conv


def test_empty_db_reports_unknown_costs_never_zero(db_session: Session) -> None:
    cfg = Settings(app_env="test", llm_provider="openai")
    summary = compute_analytics_summary(db_session, settings=cfg)

    assert summary["observed"]["total_ndr_events_processed"] == 0
    assert summary["observed"]["customer_contact_rate"] is None
    assert summary["observed"]["reattempt_success_rate"] is None
    assert summary["costs"]["completeness"] == "unknown"
    assert summary["costs"]["known_total_cost_inr"] is None
    assert summary["costs"]["cost_per_rescued_shipment_inr"] is None
    assert set(summary["costs"]["unknown_components"]) == {"llm", "messaging", "infrastructure", "ops_other"}
    for comp in summary["costs"]["components"].values():
        assert comp["status"] == "unknown"
        assert comp["amount_inr"] is None


def test_all_ten_metrics_and_rescued_vs_scheduled_separation(db_session: Session) -> None:
    base = datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc)

    # 1. Scheduled reattempt + DELIVERED (rescued!) -> 30 min
    c1 = _add_case(
        db_session,
        ndr_id="NDR00001",
        awb="AWB00001",
        brand="boAt",
        attempt_no=1,
        attempted_at=base,
        shipment_status="DELIVERED",
        conv_state="RESOLVED",
        contacted=True,
        resolved_minutes=30,
        action_type="reattempt",
    )
    # 2. Scheduled reattempt ONLY (NOT delivered yet -> NOT rescued!) -> 60 min
    _add_case(
        db_session,
        ndr_id="NDR00002",
        awb="AWB00002",
        brand="boAt",
        attempt_no=1,
        attempted_at=base,
        shipment_status="REATTEMPT_SCHEDULED",
        conv_state="RESOLVED",
        contacted=True,
        resolved_minutes=60,
        action_type="reattempt",
    )
    # 3. Address update + DELIVERED (rescued!) -> 90 min
    _add_case(
        db_session,
        ndr_id="NDR00003",
        awb="AWB00003",
        brand="Plum",
        attempt_no=1,
        attempted_at=base,
        shipment_status="DELIVERED",
        conv_state="RESOLVED",
        contacted=True,
        resolved_minutes=90,
        action_type="address",
    )
    # 4. Actual RTO confirmed -> 120 min
    _add_case(
        db_session,
        ndr_id="NDR00004",
        awb="AWB00004",
        brand="Plum",
        attempt_no=1,
        attempted_at=base,
        shipment_status="RTO_CONFIRMED",
        conv_state="RESOLVED",
        contacted=True,
        resolved_minutes=120,
        action_type="rto",
    )
    # 5. No-reply escalated to ops (predicted RTO risk, NOT actual RTO)
    _add_case(
        db_session,
        ndr_id="NDR00005",
        awb="AWB00005",
        brand="boAt",
        attempt_no=2,
        attempted_at=base,
        shipment_status="NDR_OPEN",
        conv_state="ESCALATED_TO_OPS",
        contacted=False,
        resolved_minutes=None,
        action_type=None,
    )

    cfg = Settings(
        app_env="test",
        llm_provider="openai",
        llm_input_cost_per_1k_inr=0.10,
        llm_output_cost_per_1k_inr=0.30,
        # Leave infra & ops_other unset -> must report as unknown!
    )
    # Record 10,000 input + 5,000 output tokens => 1.0 + 1.5 = 2.50 INR
    record_llm_cost(db_session, conversation_id=c1.id, provider="openai", input_tokens=10000, output_tokens=5000, settings=cfg)
    # Record 4.00 INR messaging cost
    record_cost_event(db_session, conversation_id=c1.id, category="messaging", provider="bsp", cost_inr=4.00)

    summary = compute_analytics_summary(db_session, settings=cfg)
    obs = summary["observed"]
    costs = summary["costs"]

    assert obs["total_ndr_events_processed"] == 5
    assert obs["confirmed_customer_contacts"] == 4
    assert obs["customer_contact_rate"] == 0.8
    assert obs["successful_customer_conversations"] == 4
    assert obs["scheduled_reattempts"] == 2
    assert obs["rescued_shipments"] == 2  # AWB00001 + AWB00003 (NOT AWB00002!)
    assert obs["delivered_after_reattempt"] == 1
    assert obs["reattempt_success_rate"] == 0.5  # 1 delivered / 2 scheduled
    assert obs["actual_rto_count"] == 1
    assert obs["rto_rate"] == 0.2
    assert obs["predicted_rto_risk_count"] == 1  # AWB00005 separated from actual RTO
    assert obs["median_resolution_time_minutes"] == 75.0
    assert obs["average_resolution_time_minutes"] == 75.0
    assert obs["human_escalation_count"] == 1
    assert obs["human_escalation_rate"] == 0.2

    # Cost check: 2.50 + 4.00 = 6.50 INR / 2 rescued shipments = 3.25 INR/rescue (partial due to unknown infra/ops)
    assert costs["completeness"] == "partial"
    assert set(costs["unknown_components"]) == {"infrastructure", "ops_other"}
    assert costs["known_total_cost_inr"] == 6.5
    assert costs["denominator_rescued_shipments"] == 2
    assert costs["cost_per_rescued_shipment_inr"] == 3.25
    assert costs["exceeds_cost_threshold"] is False


def test_analytics_api_auth_and_brand_filter(client: TestClient, db_session: Session) -> None:
    base = datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc)
    _add_case(
        db_session,
        ndr_id="NDRAPI01",
        awb="AWBAPI01",
        brand="Wakefit",
        attempt_no=1,
        attempted_at=base,
        shipment_status="DELIVERED",
        conv_state="RESOLVED",
        contacted=True,
        resolved_minutes=40,
        action_type="reattempt",
    )

    # Unauthenticated -> 401
    assert client.get("/api/v1/analytics/summary").status_code == 401
    assert client.get("/api/v1/analytics/costs").status_code == 401

    headers = {"X-Ops-Token": "dev-ops-viewer-token"}
    r = client.get("/api/v1/analytics/summary?brand=Wakefit", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["scope"]["brand_filter"] == "Wakefit"
    assert body["observed"]["total_ndr_events_processed"] == 1
    assert body["observed"]["rescued_shipments"] == 1
    assert "pilot_targets" in body and "formulas" in body

    r_costs = client.get("/api/v1/analytics/costs", headers=headers)
    assert r_costs.status_code == 200
    assert "costs" in r_costs.json() and "recent_records" in r_costs.json()
