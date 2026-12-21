"""Async SQLAlchemy engine and session factory helpers."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def make_engine(database_url: str) -> AsyncEngine:
    """Create an async SQLAlchemy engine."""
    return create_async_engine(database_url, pool_pre_ping=True)


def make_session_factory(
    database_url_or_engine: str | AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    """Create an async session maker bound to a URL or an existing AsyncEngine."""
    engine = (
        make_engine(database_url_or_engine)
        if isinstance(database_url_or_engine, str)
        else database_url_or_engine
    )
    return async_sessionmaker(engine, expire_on_commit=False)
