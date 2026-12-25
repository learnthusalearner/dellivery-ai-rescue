from collections.abc import Generator
from pathlib import Path
from urllib.parse import urlparse

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.config import get_settings


def normalize_database_url(database_url: str) -> str:
    """Normalize Render/Supabase postgres:// or postgresql:// URLs to SQLAlchemy psycopg v3 format."""
    url = (database_url or "").strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url.removeprefix("postgres://")
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql://")
    return url


def _ensure_sqlite_parent_dir(database_url: str) -> None:
    if database_url.startswith("sqlite:///") and not database_url.endswith(":memory:"):
        raw_path = database_url.removeprefix("sqlite:///")
        db_path = Path(raw_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)


def _is_remote_postgres(url: str) -> bool:
    if not url.startswith("postgresql"):
        return False
    parsed = urlparse(url.replace("postgresql+psycopg://", "postgresql://"))
    host = (parsed.hostname or "").lower()
    return host not in {"", "localhost", "127.0.0.1", "::1"}


def _is_supabase_pooler(url: str) -> bool:
    if not url.startswith("postgresql"):
        return False
    parsed = urlparse(url.replace("postgresql+psycopg://", "postgresql://"))
    host = (parsed.hostname or "").lower()
    return host.endswith(".pooler.supabase.com") or parsed.port == 6543


def _is_supabase_direct_ipv6_host(url: str) -> bool:
    if not url.startswith("postgresql"):
        return False
    parsed = urlparse(url.replace("postgresql+psycopg://", "postgresql://"))
    host = (parsed.hostname or "").lower()
    return host.startswith("db.") and host.endswith(".supabase.co")


def create_db_engine(database_url: str | None = None, *, use_null_pool: bool | None = None) -> Engine:
    settings = get_settings()
    raw_url = database_url or settings.database_url
    url = normalize_database_url(raw_url)
    _ensure_sqlite_parent_dir(url)

    connect_args: dict[str, object] = {}
    engine_kwargs: dict[str, object] = {"future": True, "pool_pre_ping": True}

    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
    elif url.startswith("postgresql"):
        if "sslmode=" not in url.lower() and _is_remote_postgres(url):
            connect_args["sslmode"] = "require"
        is_pooler = _is_supabase_pooler(url)
        if is_pooler:
            # Supabase Transaction Pooler (PgBouncer/Supavisor on :6543) does not support
            # psycopg v3 server-side prepared statements across pooled transactions.
            connect_args["prepare_threshold"] = None
        null_pool = (settings.db_use_null_pool or is_pooler) if use_null_pool is None else use_null_pool
        if null_pool:
            engine_kwargs["poolclass"] = NullPool
        else:
            engine_kwargs["pool_recycle"] = 300
            engine_kwargs["pool_size"] = 5
            engine_kwargs["max_overflow"] = 5

    engine = create_engine(url, connect_args=connect_args, **engine_kwargs)

    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn, _connection_record) -> None:  # type: ignore[no-untyped-def]
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA busy_timeout=5000;")
            cursor.close()

    return engine


engine = create_db_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
