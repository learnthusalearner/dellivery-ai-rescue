from logging.config import fileConfig

from alembic import context

from app.config import get_settings
from app.db.base import Base
from app.db.session import _is_supabase_direct_ipv6_host, create_db_engine, normalize_database_url
import app.db.models  # noqa: F401 - register all ORM models on Base.metadata

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def get_url() -> str:
    return normalize_database_url(get_settings().database_url)


def run_migrations_offline() -> None:
    url = get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=url.startswith("sqlite"),
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = get_url()
    # Use create_db_engine directly (avoids configparser '%' issues with URL-encoded Supabase passwords)
    connectable = create_db_engine(url, use_null_pool=True)

    try:
        with connectable.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                render_as_batch=url.startswith("sqlite"),
            )
            with context.begin_transaction():
                context.run_migrations()
    except Exception as exc:
        if _is_supabase_direct_ipv6_host(url) and "network is unreachable" in str(exc).lower():
            raise RuntimeError(
                "Supabase direct host 'db.<project-ref>.supabase.co:5432' is IPv6-only and unreachable "
                "from IPv4-only environments like Render. Update DATABASE_URL to your Supabase IPv4 "
                "Pooler URI (Supabase Dashboard -> Connect -> Transaction pooler port 6543 or Session "
                "pooler port 5432, e.g. postgresql://postgres.<project-ref>:<password>@aws-1-<region>.pooler.supabase.com:6543/postgres?sslmode=require)."
            ) from exc
        raise
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
