import logging
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.time_utils import utc_now
from app.db.models import (
    AuditEvent,
    BackgroundJob,
    Conversation,
    ConversationMessage,
    CustomerConsent,
    NDREvent,
    Shipment,
)
from app.ingestion.poller import IncrementalNDRPoller
from app.messaging.base import MessagingProvider, get_messaging_provider
from app.tms.client import TMSClient, TMSClientError

logger = logging.getLogger("app.jobs.worker")

_INITIAL_OUTREACH_TEMPLATES: dict[str, str] = {
    "en": "Hi {name}, your {brand} order ({awb}) could not be delivered. Please reply to reschedule delivery, update address, switch to online payment, or cancel. Reply STOP to opt out.",
    "hi": "नमस्ते {name}, आपका {brand} ऑर्डर ({awb}) डिलीवर नहीं हो सका। नई तारीख चुनने, पता सुधारने, ऑनलाइन भुगतान करने या रद्द करने के लिए जवाब दें। संदेश बंद करने के लिए STOP लिखें।",
    "hinglish": "Hi {name}, aapka {brand} order ({awb}) deliver nahi ho paya. Nayi date choose karne, address update karne, online pay karne ya cancel karne ke liye reply karein. STOP likhein opt-out ke liye.",
    "ta": "வணக்கம் {name}, உங்கள் {brand} ஆர்டர் ({awb}) டெலிவரி செய்ய முடியவில்லை. மீண்டும் டெலிவரி, முகவரி மாற்றம், ஆன்லைன் கட்டணம் அல்லது ரத்து செய்ய பதில் அனுப்பவும். நிறுத்த STOP என அனுப்பவும்.",
}


def enqueue_job(
    db: Session,
    *,
    job_type: str,
    dedupe_key: str,
    payload: dict | None = None,
    priority: int = 50,
    run_after: datetime | None = None,
    max_attempts: int = 5,
) -> BackgroundJob | None:
    """Idempotently enqueue a persistent background job keyed by dedupe_key."""
    existing = db.scalar(select(BackgroundJob).where(BackgroundJob.dedupe_key == dedupe_key))
    if existing is not None:
        return None
    job = BackgroundJob(
        job_type=job_type,
        priority=priority,
        dedupe_key=dedupe_key,
        payload_json=payload or {},
        status="PENDING",
        max_attempts=max_attempts,
        run_after=run_after or utc_now(),
    )
    db.add(job)
    try:
        db.commit()
        db.refresh(job)
        return job
    except IntegrityError:
        db.rollback()
        return None


class BackgroundJobProcessor:
    """Persistent, restart-safe background job processor."""

    def __init__(
        self,
        *,
        tms_client: TMSClient | None = None,
        messaging_provider: MessagingProvider | None = None,
        settings: Settings | None = None,
        lease_seconds: int = 120,
    ) -> None:
        self._settings = settings or get_settings()
        self._tms_client = tms_client
        self._messaging = messaging_provider or get_messaging_provider(self._settings)
        self._lease_seconds = lease_seconds

    def reclaim_stale_jobs(self, db: Session) -> int:
        """Recover jobs left in RUNNING state after an unclean restart."""
        now = utc_now()
        stale = db.scalars(
            select(BackgroundJob).where(
                and_(
                    BackgroundJob.status == "RUNNING",
                    BackgroundJob.locked_until.is_not(None),
                    BackgroundJob.locked_until < now,
                )
            )
        ).all()
        for job in stale:
            job.status = "RETRY"
            job.locked_until = None
            job.run_after = now
            job.last_error = "Reclaimed after worker restart / expired lease"
        if stale:
            db.commit()
            logger.warning("Reclaimed stale background jobs", extra={"extra_data": {"count": len(stale)}})
        return len(stale)

    def _claim_next_job(self, db: Session) -> BackgroundJob | None:
        now = utc_now()
        job = db.scalar(
            select(BackgroundJob)
            .where(
                and_(
                    or_(BackgroundJob.status == "PENDING", BackgroundJob.status == "RETRY"),
                    BackgroundJob.run_after <= now,
                )
            )
            .order_by(BackgroundJob.priority.asc(), BackgroundJob.run_after.asc(), BackgroundJob.created_at.asc())
            .limit(1)
        )
        if job is None:
            return None
        job.status = "RUNNING"
        job.attempts += 1
        job.locked_until = now + timedelta(seconds=self._lease_seconds)
        db.commit()
        db.refresh(job)
        return job

    def _handle_send_initial_outreach(self, db: Session, job: BackgroundJob) -> None:
        conv_id = job.payload_json["conversation_id"]
        conv = db.get(Conversation, conv_id)
        if conv is None:
            return

        shipment = db.get(Shipment, conv.awb)
        ndr = db.get(NDREvent, conv.ndr_id)
        if shipment is None or ndr is None:
            return

        # Re-check opt-out consent synchronously before sending anything
        consent = db.scalar(select(CustomerConsent).where(CustomerConsent.phone_hash == shipment.phone_hash))
        if consent is not None and consent.status == "OPTED_OUT":
            conv.state = "SUPPRESSED_OPT_OUT"
            db.commit()
            return

        if conv.control_mode != "AI" or conv.state not in {"QUEUED", "OUTREACH_PENDING_PROVIDER"}:
            return

        template = _INITIAL_OUTREACH_TEMPLATES.get(conv.active_language, _INITIAL_OUTREACH_TEMPLATES["en"])
        content = template.format(name=shipment.customer_name, brand=shipment.brand, awb=shipment.awb)

        delivery = self._messaging.send_message(
            conversation_id=conv.id,
            awb=shipment.awb,
            recipient_token=shipment.phone_hash,
            content=content,
            language=conv.active_language,
        )

        if delivery.confirmed_delivery and delivery.status == "DELIVERED":
            # Only mark OUTREACH_SENT when a real provider confirms delivery
            conv.state = "OUTREACH_SENT"
            conv.first_outbound_at = utc_now()
            db.add(
                ConversationMessage(
                    conversation_id=conv.id,
                    direction="outbound",
                    sender_type="ai",
                    content=content,
                    detected_language=conv.active_language,
                    provider_msg_id=delivery.provider_msg_id,
                )
            )
            db.add(
                AuditEvent(
                    entity_type="conversation",
                    entity_id=conv.id,
                    event_type="OUTREACH_DELIVERED",
                    actor_type="system",
                    metadata_redacted={"awb": conv.awb, "provider": delivery.provider_name},
                )
            )
            db.commit()
        elif delivery.status == "SIMULATED":
            # Dev simulator: clearly mark simulated; do NOT claim real customer contact
            conv.state = "OUTREACH_SIMULATED"
            db.add(
                ConversationMessage(
                    conversation_id=conv.id,
                    direction="outbound",
                    sender_type="ai",
                    content=content,
                    detected_language=conv.active_language,
                    provider_msg_id=delivery.provider_msg_id,
                )
            )
            db.add(
                AuditEvent(
                    entity_type="conversation",
                    entity_id=conv.id,
                    event_type="OUTREACH_SIMULATED",
                    actor_type="system",
                    metadata_redacted={"awb": conv.awb, "provider": delivery.provider_name},
                )
            )
            db.commit()
        elif delivery.status == "NOT_CONFIGURED":
            conv.state = "OUTREACH_PENDING_PROVIDER"
            db.add(
                AuditEvent(
                    entity_type="conversation",
                    entity_id=conv.id,
                    event_type="OUTREACH_DEFERRED_NO_PROVIDER",
                    actor_type="system",
                    metadata_redacted={"awb": conv.awb, "detail": delivery.detail},
                )
            )
            db.commit()
        else:
            raise RuntimeError(f"Messaging delivery failed: {delivery.detail or delivery.status}")

    def _handle_poll_ndr_feed(self, db: Session, job: BackgroundJob) -> None:
        if self._tms_client is None:
            raise RuntimeError("TMSClient is required to execute POLL_NDR_FEED jobs.")
        status = job.payload_json.get("status", "open")
        per_page = int(job.payload_json.get("per_page", 50))
        max_pages = job.payload_json.get("max_pages")
        poller = IncrementalNDRPoller(
            self._tms_client,
            status=status,
            per_page=per_page,
            settings=self._settings,
        )
        poller.poll(db, max_pages=max_pages)

    def process_next_job(self, db: Session) -> BackgroundJob | None:
        """Claim and execute the highest-priority due job with retry/dead-letter handling."""
        self.reclaim_stale_jobs(db)
        job = self._claim_next_job(db)
        if job is None:
            return None

        try:
            if job.job_type == "SEND_INITIAL_OUTREACH":
                self._handle_send_initial_outreach(db, job)
            elif job.job_type == "POLL_NDR_FEED":
                self._handle_poll_ndr_feed(db, job)
            else:
                raise ValueError(f"Unsupported job_type: {job.job_type}")

            job.status = "SUCCEEDED"
            job.locked_until = None
            job.last_error = None
            db.commit()
            return job

        except (TMSClientError, Exception) as exc:
            backoff_s = min(2 ** job.attempts, 300)
            job.locked_until = None
            job.last_error = f"{type(exc).__name__}: {str(exc)[:450]}"
            if job.attempts < job.max_attempts:
                job.status = "RETRY"
                job.run_after = utc_now() + timedelta(seconds=backoff_s)
            else:
                job.status = "DEAD_LETTER"
            db.commit()
            logger.warning(
                "Background job failed",
                extra={
                    "extra_data": {
                        "job_id": job.id,
                        "job_type": job.job_type,
                        "status": job.status,
                        "attempts": job.attempts,
                        "error": type(exc).__name__,
                    }
                },
            )
            return job

    def drain_due_jobs(self, db: Session, *, limit: int = 50) -> int:
        """Process up to `limit` currently due jobs."""
        processed = 0
        while processed < limit:
            job = self.process_next_job(db)
            if job is None:
                break
            processed += 1
        return processed
