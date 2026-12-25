import logging
from typing import Any

from fastapi import APIRouter, Depends, status
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.errors import DomainValidationError
from app.db.models import AuditEvent
from app.db.session import get_db
from app.ingestion.service import ingest_ndr_event
from app.tms.client import TMSClient, TMSClientError
from app.tms.schemas import TMSNdrEvent

logger = logging.getLogger("app.webhooks")

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def get_tms_client(settings: Settings = Depends(get_settings)) -> TMSClient:
    return TMSClient(settings=settings)


def _extract_ndr_event(raw_body: dict[str, Any]) -> tuple[str, TMSNdrEvent]:
    """Extract event type and TMSNdrEvent from either envelope {event, data} or flat payload."""
    event_name = str(raw_body.get("event") or "ndr.created")
    candidate: Any = raw_body.get("data") or raw_body.get("ndr") or raw_body
    try:
        ndr_event = TMSNdrEvent.model_validate(candidate)
    except ValidationError as exc:
        raise DomainValidationError(
            "Invalid ndr.created webhook payload schema.",
            details=[{"loc": list(e.get("loc", [])), "msg": e.get("msg", "")} for e in exc.errors()],
        ) from exc
    return event_name, ndr_event


@router.post("/tms", status_code=status.HTTP_202_ACCEPTED)
def receive_tms_webhook(
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    tms_client: TMSClient = Depends(get_tms_client),
) -> dict[str, Any]:
    """Receive ndr.created webhook events from Dellivery TMS.

    Security Note:
    Webhook authentication / HMAC signature verification is NOT documented by the TMS API.
    We do not invent an undocumented signature scheme; instead we apply compensating controls:
    1. Strict Pydantic validation of the ndr.created payload.
    2. Server-side verification against GET /v1/ndr?awb={awb} when webhook_verify_with_tms=True.
    3. Idempotent deduplication by ndr_id and PII-safe audit logging.
    """
    event_name, ndr_event = _extract_ndr_event(payload)
    if event_name != "ndr.created":
        return {"accepted": False, "ignored_event": event_name}

    # Compensating control: verify the NDR actually exists in TMS before trusting unauthenticated webhook
    if settings.webhook_verify_with_tms:
        try:
            page = tms_client.list_ndr(status="open", page=1, per_page=10, awb=ndr_event.awb)
        except TMSClientError as exc:
            logger.warning(
                "TMS webhook verification call failed",
                extra={"extra_data": {"awb": ndr_event.awb, "ndr_id": ndr_event.ndr_id, "error": str(exc)}},
            )
            raise DomainValidationError("Unable to verify webhook event against TMS.") from exc

        matching = [item for item in page.data if item.ndr_id == ndr_event.ndr_id]
        if not matching:
            db.add(
                AuditEvent(
                    entity_type="webhook",
                    entity_id=ndr_event.ndr_id,
                    event_type="WEBHOOK_REJECTED_UNVERIFIED",
                    actor_type="system",
                    metadata_redacted={"awb": ndr_event.awb, "event": event_name},
                )
            )
            db.commit()
            raise DomainValidationError(
                "Webhook event could not be verified against TMS authoritative NDR feed."
            )
        # Prefer the authoritative TMS record over the untrusted webhook body
        ndr_event = matching[0]

    result = ingest_ndr_event(db, ndr_event, source="webhook", tms_status="open", settings=settings)
    return {
        "accepted": True,
        "event": event_name,
        "ndr_id": result.ndr_id,
        "awb": result.awb,
        "ingested": result.ingested,
        "duplicate": result.duplicate,
    }
