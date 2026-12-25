import logging

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.time_utils import utc_now
from app.db.session import get_db
from app.ingestion.poller import IncrementalNDRPoller
from app.jobs.worker import BackgroundJobProcessor
from app.schemas.validation import HealthResponse
from app.security.auth import OpsUser, require_ops_role
from app.tms.client import TMSClient

logger = logging.getLogger("app.health")

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/health", response_model=HealthResponse)
def health_check(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    db_status = "ok"
    alembic_rev: str | None = None
    try:
        db.execute(text("SELECT 1"))
        try:
            row = db.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).first()
            if row:
                alembic_rev = str(row[0])
        except Exception:
            alembic_rev = None
    except Exception as exc:
        logger.error("Health check DB failure: %s", type(exc).__name__)
        db_status = "error"

    overall = "ok" if db_status == "ok" else "degraded"
    dialect_name = db.bind.dialect.name if db.bind is not None else "unknown"
    payload = HealthResponse(
        status=overall,
        app_name=settings.app_name,
        environment=settings.app_env,
        database=db_status,  # type: ignore[arg-type]
        database_dialect=dialect_name,
        alembic_revision=alembic_rev,
        delivery_timezone=settings.delivery_timezone,
        messaging_provider=settings.messaging_provider,
        tms_configured=bool(settings.tms_api_key.get_secret_value().strip()),
        timestamp_utc=utc_now(),
    )
    if overall != "ok":
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=payload.model_dump(mode="json"))
    return payload


@router.post("/poll-now")
def trigger_poll_and_drain(
    max_pages: int = Query(default=2, ge=1, le=20),
    drain_jobs: int = Query(default=25, ge=0, le=200),
    db: Session = Depends(get_db),
    _user: OpsUser = Depends(require_ops_role("admin")),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Admin/Cron trigger for incremental NDR polling and background job draining (Render free-tier compatible)."""
    with TMSClient(settings=settings, max_retries=3) as tms:
        poller = IncrementalNDRPoller(tms, status="open", per_page=50, settings=settings)
        poll_summary = poller.poll(db, max_pages=max_pages)
        processed = 0
        if drain_jobs > 0:
            worker = BackgroundJobProcessor(tms_client=tms, settings=settings)
            processed = worker.drain_due_jobs(db, limit=drain_jobs)
    return {
        "feed": poll_summary.feed_name,
        "pages_fetched": poll_summary.pages_fetched,
        "seen": poll_summary.seen,
        "ingested": poll_summary.ingested,
        "duplicates": poll_summary.duplicates,
        "completed_cycle": poll_summary.completed_cycle,
        "jobs_processed": processed,
    }
