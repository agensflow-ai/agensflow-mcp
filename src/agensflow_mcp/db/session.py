"""Async SQLAlchemy session management."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from agensflow_mcp.config import get_settings
from agensflow_mcp.db.models import Base  # noqa: F401  # Base is used in init_db

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _normalize_db_url(url: str) -> str:
    """Map DO-style postgres URLs to the async psycopg driver SQLAlchemy needs.

    DO Managed Postgres provides URLs like:
        postgresql://doadmin:pw@host:25060/defaultdb?sslmode=require
    SQLAlchemy's async engine needs an explicit driver:
        postgresql+psycopg://...
    """
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_async_engine(
            _normalize_db_url(settings.database_url), echo=False, future=True
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _session_factory


@asynccontextmanager
async def get_session() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def init_db() -> None:
    """Create all tables. For dev/SQLite — production uses alembic migrations.

    For file-backed SQLite URLs, ensures the parent directory exists before
    SQLite tries to open the file (it doesn't auto-create directories).
    """
    settings = get_settings()
    db_url = _normalize_db_url(settings.database_url)
    if db_url.startswith("sqlite") and ":memory:" not in db_url:
        # Extract path from URL forms like:
        #   sqlite+aiosqlite:///./data/agensflow.db
        #   sqlite:///absolute/path.db
        from pathlib import Path
        from urllib.parse import urlparse

        parsed = urlparse(db_url)
        # parsed.path looks like '/./data/agensflow.db' for relative,
        # '/absolute/path.db' for absolute. Strip leading slash for relative.
        db_path_str = parsed.path
        if db_path_str.startswith("/./") or db_path_str.startswith("//"):
            db_path_str = db_path_str.lstrip("/")
        db_path = Path(db_path_str)
        if db_path.parent and not db_path.parent.exists():
            db_path.parent.mkdir(parents=True, exist_ok=True)

    # Give overlay plugins a chance to define companion tables on the shared Base
    # BEFORE create_all() runs, so their tables get created in the same sweep.
    from agensflow_mcp.extensions import model_extensions

    for register_fn in model_extensions():
        register_fn(Base)

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
