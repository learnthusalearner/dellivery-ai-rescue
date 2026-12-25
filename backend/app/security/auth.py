import hmac
from dataclasses import dataclass
from typing import Literal

from fastapi import Depends, Header, HTTPException, status

from app.config import Settings, get_settings

OpsRole = Literal["viewer", "agent", "admin"]


@dataclass(frozen=True)
class OpsUser:
    user_id: str
    role: OpsRole


def _extract_token(x_ops_token: str | None, authorization: str | None) -> str | None:
    if x_ops_token and x_ops_token.strip():
        return x_ops_token.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def get_current_ops_user(
    x_ops_token: str | None = Header(default=None, alias="X-Ops-Token"),
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_ops_user: str | None = Header(default=None, alias="X-Ops-User"),
    settings: Settings = Depends(get_settings),
) -> OpsUser:
    """Authenticate operations users via constant-time token comparison."""
    token = _extract_token(x_ops_token, authorization)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing operations authentication token.",
        )

    role_tokens: list[tuple[OpsRole, str, str]] = [
        ("admin", settings.ops_admin_token.get_secret_value().strip(), "ops_admin"),
        ("agent", settings.ops_agent_token.get_secret_value().strip(), "ops_agent"),
        ("viewer", settings.ops_viewer_token.get_secret_value().strip(), "ops_viewer"),
    ]
    is_prod_like = settings.app_env in {"staging", "production"}
    for role, expected, default_uid in role_tokens:
        if not expected:
            continue
        if is_prod_like and expected.startswith("dev-ops-"):
            # Never allow default development tokens in staging/production
            continue
        if hmac.compare_digest(token, expected):
            uid = (x_ops_user or default_uid).strip()[:64] or default_uid
            return OpsUser(user_id=uid, role=role)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid operations authentication token.",
    )


def require_ops_role(*allowed_roles: OpsRole):
    """FastAPI dependency enforcing role-based authorization for ops endpoints."""

    def _dependency(user: OpsUser = Depends(get_current_ops_user)) -> OpsUser:
        if user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{user.role}' is not authorized for this operation.",
            )
        return user

    return _dependency
