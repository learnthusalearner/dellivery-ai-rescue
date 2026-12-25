import json
import logging
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logging import JsonFormatter, PIIScrubbingFilter
from app.core.time_utils import utc_now, validate_reattempt_date_ist
from app.db.models import (
    AuditEvent,
    Conversation,
    ConversationMessage,
    CostRecord,
    CustomerConsent,
    HumanAgentAssignment,
    NDREvent,
    ResolutionAttempt,
    Shipment,
    TMSActionLog,
)
from app.schemas.validation import AddressUpdateInput, ReattemptScheduleInput
from app.security.pii import PIIVault, hash_phone, mask_phone, redact_pii_data, redact_pii_text


EXPECTED_TABLES = {
    "shipments",
    "ndr_events",
    "conversations",
    "conversation_messages",
    "customer_consents",
    "resolution_attempts",
    "tms_action_logs",
    "human_agent_assignments",
    "audit_events",
    "cost_records",
    "alembic_version",
}


def test_alembic_migrations_create_all_tables(db_session: Session) -> None:
    inspector = inspect(db_session.bind)
    tables = set(inspector.get_table_names())
    assert EXPECTED_TABLES.issubset(tables)


def test_health_endpoint_ok(client: TestClient) -> None:
    resp = client.get("/api/v1/system/health")
    assert resp.status_code == 200
    assert "X-Trace-Id" in resp.headers
    body = resp.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    assert body["alembic_revision"] is not None
    assert body["delivery_timezone"] == "Asia/Kolkata"
    assert body["messaging_provider"] == "simulator"


def test_duplicate_ndr_and_duplicate_active_tms_action_blocked(db_session: Session) -> None:
    vault = PIIVault("", app_env="test")
    now = utc_now()

    shipment = Shipment(
        awb="DLVTEST0001",
        brand="boAt",
        payment_mode="COD",
        cod_amount=799,
        customer_name="Priya Iyer",
        phone_hash=hash_phone("9876543210", "test-salt"),
        phone_encrypted=vault.encrypt("9876543210"),
        address_encrypted=vault.encrypt("Flat 302, Shanti Apartments"),
        city="Pune",
        pincode="411021",
        preferred_language="en",
        items_json=[{"sku": "SKU1", "name": "Trimmer", "qty": 1}],
    )
    db_session.add(shipment)
    db_session.commit()

    ndr1 = NDREvent(
        ndr_id="NDRTEST0001",
        awb="DLVTEST0001",
        reason_code="CUSTOMER_NOT_REACHABLE",
        courier_remark="Phone switched off",
        attempt_no=1,
        attempted_at=now,
        sla_due_at=now + timedelta(minutes=30),
    )
    db_session.add(ndr1)
    db_session.commit()

    # Duplicate ndr_id must fail
    ndr_dup = NDREvent(
        ndr_id="NDRTEST0001",
        awb="DLVTEST0001",
        reason_code="CUSTOMER_NOT_REACHABLE",
        courier_remark="Duplicate webhook",
        attempt_no=1,
        attempted_at=now,
        sla_due_at=now + timedelta(minutes=30),
    )
    db_session.add(ndr_dup)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    # Duplicate active reattempt action for same NDR must fail even with different idempotency key
    action1 = TMSActionLog(
        ndr_id="NDRTEST0001",
        awb="DLVTEST0001",
        action_type="reattempt",
        idempotency_key="idem-key-1",
        request_payload_redacted={"date": "2026-12-26", "slot": "evening"},
        status="UNKNOWN_TIMEOUT",
    )
    db_session.add(action1)
    db_session.commit()

    action2 = TMSActionLog(
        ndr_id="NDRTEST0001",
        awb="DLVTEST0001",
        action_type="reattempt",
        idempotency_key="idem-key-2",
        request_payload_redacted={"date": "2026-12-26", "slot": "evening"},
        status="PENDING",
    )
    db_session.add(action2)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_core_models_roundtrip(db_session: Session) -> None:
    vault = PIIVault("", app_env="test")
    now = utc_now()
    ph = hash_phone("+91 9876543210", "salt")

    db_session.add(
        Shipment(
            awb="DLVTEST0002",
            brand="Plum",
            payment_mode="COD",
            cod_amount=499,
            customer_name="Arjun Rao",
            phone_hash=ph,
            phone_encrypted=vault.encrypt("9876543210"),
            address_encrypted=vault.encrypt("House 14, Kamaraj Nagar"),
            city="Chennai",
            pincode="600020",
            preferred_language="ta",
            items_json=[{"sku": "SKU2", "name": "Face wash", "qty": 1}],
        )
    )
    db_session.add(
        NDREvent(
            ndr_id="NDRTEST0002",
            awb="DLVTEST0002",
            reason_code="ADDRESS_ISSUE",
            courier_remark="Landmark needed",
            attempt_no=1,
            attempted_at=now,
            sla_due_at=now + timedelta(minutes=30),
        )
    )
    conv = Conversation(ndr_id="NDRTEST0002", awb="DLVTEST0002", state="ACTIVE_AI", active_language="ta")
    db_session.add(conv)
    db_session.flush()

    db_session.add(
        ConversationMessage(
            conversation_id=conv.id,
            direction="inbound",
            sender_type="customer",
            content="Test message",
            detected_language="ta",
        )
    )
    db_session.add(CustomerConsent(phone_hash=ph, status="OPTED_IN", last_awb="DLVTEST0002"))
    db_session.add(
        ResolutionAttempt(
            conversation_id=conv.id,
            ndr_id="NDRTEST0002",
            action_type="address_update",
            proposed_payload={"pincode": "600020"},
            status="PROPOSED",
        )
    )
    db_session.add(
        HumanAgentAssignment(conversation_id=conv.id, agent_id="agent_fatima", handoff_reason="manual review")
    )
    db_session.add(
        AuditEvent(
            entity_type="conversation",
            entity_id=conv.id,
            event_type="TAKEOVER",
            actor_type="human_agent",
            actor_id="agent_fatima",
            metadata_redacted={"note": "checked"},
        )
    )
    db_session.add(
        CostRecord(
            conversation_id=conv.id,
            category="messaging",
            provider="simulator",
            cost_inr=0.80,
        )
    )
    db_session.commit()

    assert db_session.query(Conversation).count() == 1
    assert db_session.query(CostRecord).count() == 1


def test_ist_reattempt_date_rules_and_sunday_rejection() -> None:
    # 2026-12-25 10:00 UTC == 2026-12-25 15:30 IST (Friday)
    ref_friday = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    assert validate_reattempt_date_ist(date(2026, 12, 25), ref_friday)[0] is True  # Friday (today)
    assert validate_reattempt_date_ist(date(2026, 12, 26), ref_friday)[0] is True  # Saturday (+1)
    assert validate_reattempt_date_ist(date(2026, 12, 27), ref_friday)[0] is False  # Sunday (+2) -> rejected
    assert validate_reattempt_date_ist(date(2026, 12, 28), ref_friday)[0] is True  # Monday (+3)
    assert validate_reattempt_date_ist(date(2026, 12, 29), ref_friday)[0] is False  # Tuesday (+4) -> rejected

    # UTC-to-IST midnight boundary: 2026-12-26 19:00 UTC is already 2026-12-27 00:30 IST (Sunday)
    ref_utc_sat_ist_sun = datetime(2026, 12, 26, 19, 0, tzinfo=timezone.utc)
    assert validate_reattempt_date_ist(date(2026, 12, 26), ref_utc_sat_ist_sun)[0] is False  # Past in IST


def test_input_validation_schemas() -> None:
    # 5-digit invalid pincode must be rejected
    with pytest.raises(ValidationError):
        AddressUpdateInput(
            line1="Flat 302, Shanti Apartments",
            landmark="SBI ATM",
            city="Mumbai",
            pincode="40002",
        )

    valid_addr = AddressUpdateInput(
        line1="Flat 302, Shanti Apartments",
        landmark="SBI ATM",
        city="Mumbai",
        pincode="400021",
    )
    assert valid_addr.pincode == "400021"

    # Invalid slot rejected
    with pytest.raises(ValidationError):
        ReattemptScheduleInput(date=date(2026, 12, 26), slot="midnight")  # type: ignore[arg-type]


def test_pii_redaction_and_log_scrubbing() -> None:
    assert hash_phone("+91-9876543210", "s") == hash_phone("9876543210", "s")
    assert mask_phone("9876543210") == "******3210"

    vault = PIIVault("", app_env="test")
    cipher = vault.encrypt("9876543210")
    assert cipher != "9876543210"
    assert vault.decrypt(cipher) == "9876543210"

    with pytest.raises(ValueError):
        PIIVault("", app_env="production")

    redacted = redact_pii_text("Call 9876543210 at Flat 302, Shanti Apartments, Sector 21")
    assert "9876543210" not in redacted
    assert "Shanti Apartments" not in redacted

    scrubbed = redact_pii_data({"phone": "9876543210", "tms_api_key": "secret-key", "awb": "DLV1"})
    assert scrubbed["phone"] == "[REDACTED]"
    assert scrubbed["tms_api_key"] == "[REDACTED]"
    assert scrubbed["awb"] == "DLV1"

    # Verify JSON log formatter + filter strips PII
    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Customer phone 9876543210 updated",
        args=(),
        exc_info=None,
    )
    record.extra_data = {"phone": "9876543210", "line1": "Flat 302, Shanti Apartments", "awb": "DLV1"}
    assert PIIScrubbingFilter().filter(record) is True
    formatted = json.loads(JsonFormatter().format(record))
    assert "9876543210" not in formatted["message"]
    assert formatted["context"]["phone"] == "[REDACTED]"
    assert formatted["context"]["line1"] == "[REDACTED]"
    assert formatted["context"]["awb"] == "DLV1"
