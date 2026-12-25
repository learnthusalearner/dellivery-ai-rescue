from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.brands.service import (
    BrandConfigUpsertRequest,
    serialize_brand_config,
    slugify_brand_id,
    upsert_brand_config,
)
from app.core.errors import NotFoundError
from app.db.models import BrandConfig
from app.db.session import get_db
from app.security.auth import OpsUser, require_ops_role

router = APIRouter(prefix="/brands", tags=["brand-config"])


@router.get("")
def list_brands(
    db: Session = Depends(get_db),
    _user: OpsUser = Depends(require_ops_role("viewer", "agent", "admin")),
) -> dict:
    rows = db.scalars(select(BrandConfig).order_by(BrandConfig.brand_name.asc())).all()
    return {"items": [serialize_brand_config(r) for r in rows]}


@router.get("/{brand_id}")
def get_brand(
    brand_id: str,
    db: Session = Depends(get_db),
    _user: OpsUser = Depends(require_ops_role("viewer", "agent", "admin")),
) -> dict:
    cfg = db.get(BrandConfig, slugify_brand_id(brand_id))
    if cfg is None:
        raise NotFoundError(f"Brand configuration '{brand_id}' not found.")
    return serialize_brand_config(cfg)


@router.put("/{brand_id}")
def put_brand(
    brand_id: str,
    body: BrandConfigUpsertRequest,
    db: Session = Depends(get_db),
    user: OpsUser = Depends(require_ops_role("admin")),
) -> dict:
    cfg = upsert_brand_config(db, brand_id=brand_id, payload=body, actor_id=user.user_id)
    return serialize_brand_config(cfg)
