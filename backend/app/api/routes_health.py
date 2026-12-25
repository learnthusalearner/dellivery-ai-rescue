import logging

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.time_utils import utc_now
from app.db.session import get_db
from app.schemas.validation import HealthResponse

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
    payload = HealthResponse(
        status=overall,
        app_name=settings.app_name,
        environment=settings.app_env,
        database=db_status,  # type: ignore[arg-type]
        alembic_revision=alembic_rev,
        delivery_timezone=settings.delivery_timezone,
        messaging_provider=settings.messaging_provider,
        tms_configured=bool(settings.tms_api_key.get_secret_value().strip()),
        timestamp_utc=utc_now(),
    )
    if overall != "ok":
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=payload.model_dump(mode="json"))
    return payload
