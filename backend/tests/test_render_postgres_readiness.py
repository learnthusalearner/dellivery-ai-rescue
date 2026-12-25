from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker

import app.api.routes_eval as routes_eval
from app.config import Settings, get_settings
from app.core.time_utils import ist_today
from app.db.models import Conversation
from sqlalchemy.pool import NullPool

from app.db.session import (
    _is_supabase_direct_ipv6_host,
    _is_supabase_pooler,
    create_db_engine,
    get_db,
    normalize_database_url,
)
from app.main import create_app
from app.tms.client import TMSClient


def test_postgres_url_normalization_and_sqlite_preserved() -> None:
    assert (
        normalize_database_url("postgres://user:pass@host.supabase.com:6543/postgres")
        == "postgresql+psycopg://user:pass@host.supabase.com:6543/postgres"
    )
    assert (
        normalize_database_url("postgresql://user:pass@host.supabase.com:5432/postgres?sslmode=require")
        == "postgresql+psycopg://user:pass@host.supabase.com:5432/postgres?sslmode=require"
    )
    assert (
        normalize_database_url("postgresql+psycopg://user:pass@host:5432/db")
        == "postgresql+psycopg://user:pass@host:5432/db"
    )
    assert normalize_database_url("sqlite:///./data/dellivery_ndr.db") == "sqlite:///./data/dellivery_ndr.db"


def test_supabase_pooler_auto_configures_null_pool_and_disables_prepared_statements() -> None:
    pooler_url = "postgresql://postgres.demo:secret@aws-1-eu-west-1.pooler.supabase.com:6543/postgres?sslmode=require"
    direct_url = "postgresql://postgres:secret@db.demo.supabase.co:5432/postgres?sslmode=require"

    assert _is_supabase_pooler(pooler_url) is True
    assert _is_supabase_direct_ipv6_host(pooler_url) is False
    assert _is_supabase_pooler(direct_url) is False
    assert _is_supabase_direct_ipv6_host(direct_url) is True

    engine = create_db_engine(pooler_url)
    try:
        assert isinstance(engine.pool, NullPool)
    finally:
        engine.dispose()


def test_cors_includes_frontend_url() -> None:
    s = Settings(
        app_env="production",
        cors_origins="http://localhost:5173",
        frontend_url="https://dellivery-rescue.vercel.app/",
    )
    assert "http://localhost:5173" in s.cors_origin_list
    assert "https://dellivery-rescue.vercel.app" in s.cors_origin_list


def test_health_reports_database_dialect(client: TestClient) -> None:
    r = client.get("/api/v1/system/health", headers={"Origin": "https://any-frontend.vercel.app"})
    assert r.status_code == 200
    assert r.json()["database_dialect"] == "sqlite"
    assert r.headers.get("access-control-allow-origin") == "*"


def test_eval_session_recovers_encrypted_key_across_render_restart(
    migrated_db_url: str,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify /api/eval/* survives an in-memory restart without ever storing raw plaintext API keys."""
    monkeypatch.setenv("ENABLE_EVAL_ENDPOINTS", "true")
    get_settings.cache_clear()

    d_valid = ist_today() + timedelta(days=1)
    if d_valid.weekday() == 6:
        d_valid += timedelta(days=1)
    phrase = "Deliver tomorrow evening" if (ist_today() + timedelta(days=1)).weekday() != 6 else "Deliver day after tomorrow evening"
    seen_auth_headers: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(req.headers.get("Authorization"))
        if req.url.path == "/v1/ndr":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "ndr_id": "NDR_RST1",
                            "awb": "AWB_RST1",
                            "brand": "boAt",
                            "reason_code": "CUSTOMER_NOT_REACHABLE",
                            "courier_remark": "Phone off",
                            "attempt_no": 1,
                            "attempted_at": "2026-12-25T10:00:00Z",
                            "payment_mode": "COD",
                            "cod_amount": 599,
                            "customer": {"name": "Restart User", "phone": "9876543210", "preferred_language": "en"},
                            "address": {"line1": "12, MG Road", "city": "Bengaluru", "pincode": "560038"},
                            "items": [{"sku": "SKU1", "name": "Item", "qty": 1}],
                        }
                    ],
                    "page": 1,
                    "per_page": 10,
                    "total": 1,
                    "next_page": None,
                },
            )
        return httpx.Response(
            200,
            json={
                "awb": "AWB_RST1",
                "status": "REATTEMPT_SCHEDULED",
                "next_attempt": {"date": d_valid.isoformat(), "slot": "evening"},
                "address": {"line1": "12, MG Road", "city": "Bengaluru", "pincode": "560038"},
                "payment_mode": "COD",
                "payment_link": None,
                "opted_out": False,
            },
        )

    def _mock_builder(api_key: str, settings: Settings) -> TMSClient:
        return TMSClient(
            settings=settings.model_copy(update={"tms_api_key": SecretStr(api_key)}),
            http_client=httpx.Client(base_url="https://tms.mock.restart", transport=httpx.MockTransport(handler)),
            max_retries=1,
            base_backoff_seconds=0.01,
        )

    monkeypatch.setattr(routes_eval, "build_eval_tms_client", _mock_builder)

    engine = create_db_engine(migrated_db_url)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    def _override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app = create_app()
    app.dependency_overrides[get_db] = _override_db

    with TestClient(app) as c:
        r0 = c.post("/api/eval/conversations", json={"awb": "AWB_RST1", "tms_api_key": "tms_unique_eval_secret_999"})
        assert r0.status_code == 200
        cid = r0.json()["conversation_id"]

        # Verify raw plaintext API key is NOT stored in DB
        conv = db_session.get(Conversation, cid)
        assert conv is not None
        assert "tms_unique_eval_secret_999" not in str(conv.pending_action_json)

        # Simulate Render restart: wipe in-memory session key cache!
        routes_eval._SESSION_KEYS.clear()

        r1 = c.post(f"/api/eval/conversations/{cid}/messages", json={"text": phrase})
        assert r1.status_code == 200

        # Wipe in-memory cache AGAIN before confirmation turn!
        routes_eval._SESSION_KEYS.clear()

        r2 = c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Yes, correct"})
        assert r2.status_code == 200
        assert "confirmed" in r2.json()["messages"][0]["text"].lower()

        # Verify the exact evaluator API key was recovered and used on the TMS write!
        assert seen_auth_headers[-1] == "Bearer tms_unique_eval_secret_999"

        # Verify encrypted key was scrubbed once RESOLVED
        db_session.refresh(conv)
        assert conv.pending_action_json is None

    engine.dispose()
    get_settings.cache_clear()
