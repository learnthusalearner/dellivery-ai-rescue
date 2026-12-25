from typing import Any

from sqlalchemy.orm import Session

from app.db.models import AuditEvent
from app.security.pii import redact_pii_data


def record_audit_event(
    db: Session,
    *,
    entity_type: str,
    entity_id: str,
    event_type: str,
    actor_type: str,
    actor_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> AuditEvent:
    """Persist an AuditEvent after unconditionally redacting all PII and secrets."""
    safe_meta = redact_pii_data(metadata or {})
    event = AuditEvent(
        entity_type=entity_type,
        entity_id=entity_id,
        event_type=event_type,
        actor_type=actor_type,
        actor_id=actor_id,
        metadata_redacted=safe_meta,
    )
    db.add(event)
    return event
