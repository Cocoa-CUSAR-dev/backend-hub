"""Limits on guessing: wrong sign-in passwords and wrong researcher sign-up
codes (docs-and-plan#359, #360).

Each wrong try is kept in auth.failed_attempt (owned by src/db/auth.py). Once
a limit is reached within its window, further tries are refused with 429,
even a right one, until older tries drop out of the window. The count lives
in the database because each Vercel request may run in a fresh process.

The subject is an HMAC of the login name or account id, keyed with JWT_KEY,
so the table never holds what someone typed (people sometimes type their
password into the username box).

Two requests at the same moment may both pass the check: a limit can be
overshot by a request or two, which is fine for slowing down guessing.
"""

import hashlib
import hmac
from dataclasses import dataclass
from datetime import timedelta

from src import db
from src.clock import utc_now_naive
from src.config import settings
from src.database import Session, transaction
from src.exceptions import TooManyAttempts


@dataclass(frozen=True, slots=True)
class Limit:
    kind: str
    window: timedelta
    # Wrong tries allowed for one subject within the window.
    per_subject: int
    # Wrong tries allowed for everyone together, or None for no such limit.
    overall: int | None = None


# Ten wrong passwords for one login name in 15 minutes. A real person who
# forgot their password gets there rarely and waits a few minutes; someone
# guessing gets 40 tries an hour instead of thousands. Unknown names count
# the same way, so the answer never tells whether an account exists.
LOGIN = Limit(kind="login", window=timedelta(minutes=15), per_subject=10)

# Five wrong sign-up codes per account per hour, and 30 across all accounts:
# anyone can make accounts, so the per-account limit alone would not stop a
# guesser. A blocked hour only delays real researchers, who are few.
RESEARCHER_CODE = Limit(
    kind="researcher_code", window=timedelta(hours=1), per_subject=5, overall=30
)


def subject_of(value: str) -> str:
    """What is stored for a login name or account id: an HMAC, 64 hex chars.
    Login names are compared in lower case."""
    return hmac.new(
        settings.JWT_KEY.encode(),
        f"failed-attempt:{value.strip().lower()}".encode(),
        hashlib.sha256,
    ).hexdigest()


async def check(session: Session, limit: Limit, value: str) -> None:
    """Raise TooManyAttempts when `value` (or everyone, for an overall limit)
    has used up its wrong tries for now."""
    since = utc_now_naive() - limit.window
    if (
        await db.auth.count_failed_attempts(session, limit.kind, since, subject_of(value))
        >= limit.per_subject
    ):
        raise TooManyAttempts()
    if (
        limit.overall is not None
        and await db.auth.count_failed_attempts(session, limit.kind, since) >= limit.overall
    ):
        raise TooManyAttempts()


async def record(session: Session, limit: Limit, value: str) -> None:
    """Keep one wrong try, committed now: the caller is about to refuse the
    request, and the refusal must not roll the record back."""
    async with transaction(session):
        await db.auth.record_failed_attempt(session, limit.kind, subject_of(value), utc_now_naive())
