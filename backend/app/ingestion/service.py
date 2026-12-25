import logging
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.brands.service import get_or_create_brand_config, pick_brand_language
from app.config import Settings, get_settings
from app.core.time_utils import ensure_utc, utc_now
from app.db.models import AuditEvent, BackgroundJob, Conversation, CustomerConsent, NDREvent, Shipment
from app.security.pii import PIIVault, hash_phone
from app.tms.client import TMSClient
from app.tms.schemas import NDRStatusFilter, TMSNdrEvent

logger = logging.getLogger("app.ingestion")

_CITY_LANGUAGE_FALLBACK: dict[str, str] = {
    "chennai": "ta",
    "coimbatore": "ta",
    "bengaluru": "en",
    "bangalore": "en",
    "hyderabad": "en",
    "pune": "en",
    "delhi": "hi",
    "mumbai": "hi",
    "jaipur": "hi",
    "lucknow": "hi",
    "patna": "hi",
}


def resolve_initial_language(preferred_language: str | None, city: str) -> str:
    """Choose initial outreach language from preferred_language or city fallback."""
    if preferred_language and preferred_language.strip().lower() in {"en", "hi", "ta", "hinglish"}:
        return preferred_language.strip().lower()
    return _CITY_LANGUAGE_FALLBACK.get((city or "").strip().lower(), "en")


@dataclass(frozen=True)
class IngestResult:
    ndr_id: str
    awb: str
    ingested: bool
    duplicate: bool
    conversation_id: str | None = None
    outreach_job_id: str | None = None
    processing_status: str = "DUPLICATE"


def ingest_ndr_event(
    db: Session,
    event: TMSNdrEvent,
    *,
    source: str = "poll",
    tms_status: str = "open",
    settings: Settings | None = None,
) -> IngestResult:
    """Idempotently ingest a TMSNdrEvent into shipments, ndr_events, conversations, and outreach queue.

    - Duplicate ndr_id deliveries (from overlapping polls or webhooks) are safely ignored
      and never create duplicate conversations or duplicate outreach jobs.
    - Calculates the 30-minute contact deadline (attempted_at + 30 minutes).
    - Checks customer opt-out status before scheduling outreach.
    - Encrypts PII (phone and street address) at rest and never logs it.
    """
    cfg = settings or get_settings()

    existing = db.get(NDREvent, event.ndr_id)
    if existing is not None:
        if existing.tms_status != tms_status:
            existing.tms_status = tms_status
            db.commit()
        existing_conv = db.scalar(select(Conversation).where(Conversation.ndr_id == event.ndr_id))
        return IngestResult(
            ndr_id=event.ndr_id,
            awb=event.awb,
            ingested=False,
            duplicate=True,
            conversation_id=existing_conv.id if existing_conv else None,
            processing_status="DUPLICATE",
        )

    vault = PIIVault(cfg.pii_encryption_key.get_secret_value(), app_env=cfg.app_env)
    phone_hashed = hash_phone(event.customer.phone, cfg.pii_hash_salt.get_secret_value())
    phone_enc = vault.encrypt(event.customer.phone)
    addr_enc = vault.encrypt(event.address.line1)

    shipment = db.get(Shipment, event.awb)
    if shipment is None:
        shipment = Shipment(
            awb=event.awb,
            brand=event.brand,
            payment_mode=event.payment_mode,
            cod_amount=event.cod_amount,
            current_status="NDR_OPEN" if tms_status == "open" else "NDR_CLOSED",
            customer_name=event.customer.name,
            phone_hash=phone_hashed,
            phone_encrypted=phone_enc,
            address_encrypted=addr_enc,
            city=event.address.city,
            pincode=event.address.pincode,
            preferred_language=event.customer.preferred_language,
            items_json=[it.model_dump() for it in event.items],
            last_synced_at=utc_now(),
        )
        db.add(shipment)
    else:
        shipment.payment_mode = event.payment_mode
        shipment.cod_amount = event.cod_amount
        shipment.city = event.address.city
        shipment.pincode = event.address.pincode
        shipment.last_synced_at = utc_now()

    brand_cfg = get_or_create_brand_config(db, event.brand)

    attempted_utc = ensure_utc(event.attempted_at)
    sla_due_at = attempted_utc + timedelta(minutes=30)

    ndr_row = NDREvent(
        ndr_id=event.ndr_id,
        awb=event.awb,
        brand_id=brand_cfg.brand_id,
        reason_code=event.reason_code,
        courier_remark=event.courier_remark,
        attempt_no=event.attempt_no,
        attempted_at=attempted_utc,
        tms_status=tms_status,
        ingestion_source=source,
        sla_due_at=sla_due_at,
    )
    db.add(ndr_row)

    # Check consent / opt-out status before scheduling outreach
    consent = db.scalar(select(CustomerConsent).where(CustomerConsent.phone_hash == phone_hashed))
    is_opted_out = consent is not None and consent.status == "OPTED_OUT"

    raw_lang = resolve_initial_language(event.customer.preferred_language, event.address.city)
    active_lang = pick_brand_language(raw_lang, brand_cfg)  # type: ignore[arg-type]
    if tms_status != "open":
        conv_state = "CLOSED_EXTERNAL"
    elif is_opted_out:
        conv_state = "SUPPRESSED_OPT_OUT"
    else:
        conv_state = "QUEUED"

    conversation = Conversation(
        ndr_id=event.ndr_id,
        awb=event.awb,
        state=conv_state,
        control_mode="AI",
        active_language=active_lang,
    )
    db.add(conversation)
    db.flush()  # populate conversation.id

    outreach_job_id: str | None = None
    if conv_state == "QUEUED":
        # Priority 10 for attempt >= 2 or near SLA, 20 for standard open NDR
        priority = 10 if event.attempt_no >= 2 else 20
        job = BackgroundJob(
            job_type="SEND_INITIAL_OUTREACH",
            priority=priority,
            dedupe_key=f"outreach:{event.ndr_id}",
            payload_json={
                "ndr_id": event.ndr_id,
                "awb": event.awb,
                "conversation_id": conversation.id,
            },
            status="PENDING",
            run_after=utc_now(),
        )
        db.add(job)
        db.flush()
        outreach_job_id = job.id

    db.add(
        AuditEvent(
            entity_type="ndr_event",
            entity_id=event.ndr_id,
            event_type="NDR_INGESTED",
            actor_type="system",
            metadata_redacted={
                "awb": event.awb,
                "brand": event.brand,
                "reason_code": event.reason_code,
                "attempt_no": event.attempt_no,
                "source": source,
                "conversation_state": conv_state,
                "sla_due_at": sla_due_at.isoformat(),
            },
        )
    )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return IngestResult(
            ndr_id=event.ndr_id,
            awb=event.awb,
            ingested=False,
            duplicate=True,
            processing_status="DUPLICATE",
        )

    logger.info(
        "Ingested NDR event and initialized workflow",
        extra={
            "extra_data": {
                "ndr_id": event.ndr_id,
                "awb": event.awb,
                "reason_code": event.reason_code,
                "source": source,
                "conversation_state": conv_state,
                "outreach_job_id": outreach_job_id,
            }
        },
    )
    return IngestResult(
        ndr_id=event.ndr_id,
        awb=event.awb,
        ingested=True,
        duplicate=False,
        conversation_id=conversation.id,
        outreach_job_id=outreach_job_id,
        processing_status=conv_state,
    )


def poll_ndr_feed(
    db: Session,
    tms_client: TMSClient,
    *,
    status: NDRStatusFilter = "open",
    per_page: int = 50,
    max_pages: int | None = None,
    settings: Settings | None = None,
) -> dict[str, int]:
    """Poll GET /v1/ndr across pages until next_page is null, ingesting without duplicates."""
    ingested = 0
    duplicates = 0
    total_seen = 0

    for event in tms_client.iter_all_ndr(status=status, per_page=per_page, max_pages=max_pages):
        total_seen += 1
        res = ingest_ndr_event(db, event, source="poll", tms_status=status, settings=settings)
        if res.ingested:
            ingested += 1
        elif res.duplicate:
            duplicates += 1

    return {"seen": total_seen, "ingested": ingested, "duplicates": duplicates}
