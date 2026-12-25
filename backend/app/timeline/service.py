from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Shipment, ShipmentTimelineEvent
from app.security.pii import redact_pii_data


def append_shipment_timeline_event(
    db: Session,
    *,
    awb: str,
    event_type: str,
    actor_type: str,
    actor_id: str | None = None,
    ndr_id: str | None = None,
    conversation_id: str | None = None,
    idempotency_key: str | None = None,
    operation_status: str | None = None,
    payload: dict[str, Any] | None = None,
) -> ShipmentTimelineEvent:
    """Append an immutable, PII-redacted event to a shipment's timeline."""
    ev = ShipmentTimelineEvent(
        awb=awb,
        ndr_id=ndr_id,
        conversation_id=conversation_id,
        event_type=event_type,
        actor_type=actor_type,
        actor_id=actor_id,
        idempotency_key=idempotency_key,
        operation_status=operation_status,
        payload_redacted=redact_pii_data(payload or {}),
    )
    db.add(ev)
    return ev


def get_shipment_timeline(db: Session, awb: str) -> dict[str, Any] | None:
    """Return shipment summary + chronological append-only timeline events (zero PII)."""
    shipment = db.get(Shipment, awb)
    if shipment is None:
        return None
    events = db.scalars(
        select(ShipmentTimelineEvent)
        .where(ShipmentTimelineEvent.awb == awb)
        .order_by(ShipmentTimelineEvent.created_at.asc())
    ).all()
    return {
        "awb": shipment.awb,
        "brand": shipment.brand,
        "current_status": shipment.current_status,
        "payment_mode": shipment.payment_mode,
        "event_count": len(events),
        "events": [
            {
                "id": e.id,
                "ndr_id": e.ndr_id,
                "conversation_id": e.conversation_id,
                "event_type": e.event_type,
                "actor_type": e.actor_type,
                "actor_id": e.actor_id,
                "idempotency_key": e.idempotency_key,
                "operation_status": e.operation_status,
                "payload": e.payload_redacted,
                "created_at": e.created_at.isoformat(),
            }
            for e in events
        ],
    }
