from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analytics.service import compute_analytics_summary
from app.config import Settings, get_settings
from app.db.models import CostRecord
from app.db.session import get_db
from app.security.auth import OpsUser, require_ops_role

router = APIRouter(prefix="/analytics", tags=["analytics"])


@router.get("/summary")
def get_analytics_summary(
    brand: str | None = Query(default=None, max_length=128),
    db: Session = Depends(get_db),
    _user: OpsUser = Depends(require_ops_role("viewer", "agent", "admin")),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Return observed business KPIs, explicit formulas, cost breakdown, and separated pilot targets."""
    return compute_analytics_summary(db, brand=brand, settings=settings)


@router.get("/costs")
def get_cost_ledger(
    limit: int = Query(default=50, ge=1, le=500),
    db: Session = Depends(get_db),
    _user: OpsUser = Depends(require_ops_role("viewer", "agent", "admin")),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Return cost breakdown summary and recent persisted cost_records ledger."""
    summary = compute_analytics_summary(db, settings=settings)
    rows = db.scalars(select(CostRecord).order_by(CostRecord.created_at.desc()).limit(limit)).all()
    return {
        "costs": summary["costs"],
        "recent_records": [
            {
                "id": r.id,
                "conversation_id": r.conversation_id,
                "category": r.category,
                "provider": r.provider,
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "cost_inr": r.cost_inr,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ],
    }
