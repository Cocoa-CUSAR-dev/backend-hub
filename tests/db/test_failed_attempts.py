"""db.auth failed-attempt rows and src.auth.attempts limits against real
Postgres (docs-and-plan#359, #360)."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src import db
from src.auth import attempts
from src.auth.attempts import Limit
from src.exceptions import TooManyAttempts

NOW = datetime(2026, 11, 30, 12, 0)
SMALL = Limit(kind="test", window=timedelta(minutes=15), per_subject=2, overall=3)


async def test_counts_by_subject_and_overall_within_the_window(db_session: AsyncSession) -> None:
    for subject, at in [("a", NOW), ("a", NOW - timedelta(minutes=5)), ("b", NOW)]:
        await db.auth.record_failed_attempt(db_session, "k", subject, at)
    await db.auth.record_failed_attempt(db_session, "other", "a", NOW)

    since = NOW - timedelta(minutes=10)
    assert await db.auth.count_failed_attempts(db_session, "k", since, "a") == 2
    assert await db.auth.count_failed_attempts(db_session, "k", since, "b") == 1
    assert await db.auth.count_failed_attempts(db_session, "k", since) == 3
    assert await db.auth.count_failed_attempts(db_session, "k", NOW - timedelta(minutes=1)) == 2


async def test_old_rows_of_the_kind_are_dropped_on_write(db_session: AsyncSession) -> None:
    await db.auth.record_failed_attempt(db_session, "k", "a", NOW - timedelta(days=2))
    await db.auth.record_failed_attempt(db_session, "other", "a", NOW - timedelta(days=2))
    await db.auth.record_failed_attempt(db_session, "k", "a", NOW)

    rows = (
        await db_session.execute(text("SELECT kind FROM auth.failed_attempt ORDER BY kind"))
    ).scalars()
    assert list(rows) == ["k", "other"]


async def test_the_table_never_holds_the_typed_text(db_session: AsyncSession) -> None:
    await attempts.record(db_session, SMALL, "MySecretPassword")

    stored = (await db_session.execute(text("SELECT subject FROM auth.failed_attempt"))).scalar()
    assert stored is not None and "MySecretPassword".lower() not in stored.lower()
    assert len(stored) == 64


async def test_a_subject_is_refused_once_it_used_up_its_tries(db_session: AsyncSession) -> None:
    await attempts.check(db_session, SMALL, "farmer1")
    await attempts.record(db_session, SMALL, "farmer1")
    await attempts.record(db_session, SMALL, "Farmer1 ")  # same name, other spelling

    with pytest.raises(TooManyAttempts):
        await attempts.check(db_session, SMALL, "farmer1")
    await attempts.check(db_session, SMALL, "farmer2")


async def test_everyone_is_refused_once_the_overall_limit_is_used(db_session: AsyncSession) -> None:
    for name in ("x", "y", "z"):
        await attempts.record(db_session, SMALL, name)

    with pytest.raises(TooManyAttempts):
        await attempts.check(db_session, SMALL, "someone-new")
