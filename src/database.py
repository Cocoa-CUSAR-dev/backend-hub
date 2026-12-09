"""Async DB engine, sessions and transactions.

The `database` repo (Flyway) is the only schema owner -- this service never
creates or alters tables. Queries themselves live in src/db/, one module per
schema (CONVENTIONS.md §2).
"""

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from src.config import settings

# The type services and routers use for the session they pass to src/db/.
# Re-exported here so only src/db/ (and this file) import sqlalchemy.
Session = AsyncSession

engine = create_async_engine(settings.DATABASE_URL, pool_pre_ping=True)
async_session_maker = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    """Shared declarative base for ORM models."""


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_maker() as session:
        yield session


@asynccontextmanager
async def transaction(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """All-or-nothing block: commits if the body finishes, rolls back if it
    raises. Use it in a service when several writes must succeed together,
    e.g. saving an answer and its handler-table row.
    """
    try:
        yield session
        await session.commit()
    except BaseException:
        await session.rollback()
        raise


@asynccontextmanager
async def savepoint(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """All-or-nothing block inside the caller's transaction, which stays open:
    nothing is committed, and a failure undoes only this block. For writes
    that must not end a transaction holding a row lock (docs-and-plan#368).
    """
    async with session.begin_nested():
        yield session
