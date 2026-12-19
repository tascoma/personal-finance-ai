"""Async SQLAlchemy engine and session factory for the app's Postgres database."""

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app.core.config import get_settings


def async_database_url(url: str) -> str:
    """Return the URL with the asyncpg driver, e.g. postgresql:// -> postgresql+asyncpg://.

    DATABASE_URL stays a plain postgresql:// URL so psql and other tools can use it too.
    """
    parsed = make_url(url)
    if parsed.drivername in ("postgresql", "postgres"):
        parsed = parsed.set(drivername="postgresql+asyncpg")
    return parsed.render_as_string(hide_password=False)


_settings = get_settings()

# Creating the engine doesn't connect. The first query opens the first connection.
engine: AsyncEngine = create_async_engine(
    async_database_url(_settings.database_url),
    echo=_settings.db_echo,
    pool_pre_ping=_settings.db_pool_pre_ping,
    # Supabase's transaction pooler (port 6543) can't keep prepared statements.
    # Remove once both Render backends use the session pooler (port 5432).
    connect_args={"statement_cache_size": 0},
)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
