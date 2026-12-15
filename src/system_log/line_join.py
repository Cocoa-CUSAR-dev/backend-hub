"""Logging a LINE user from the moment they add the bot, before they have an
account (flow `line_join`: added -> opened the link page -> linked).

Until they link, their events carry a visitor id instead of an account id: a
keyed hash of the LINE user id, so the log never holds the LINE id itself.
Their LINE name is kept with the attempt so the live page can say who it is.
Linking hands those events to the account, so one person is one history, and
drops the LINE name: the account has a name of its own.

Nothing here may break the chat or the sign-in it is called from: what fails
is logged to stdout and dropped, like the rest of the system log.
"""

import hmac
import logging
from uuid import UUID, uuid4

from src import db
from src.config import settings
from src.database import async_session_maker
from src.line import client
from src.system_log import events

logger = logging.getLogger(__name__)

FLOW = "line_join"


def visitor_id(line_user_id: str) -> UUID:
    digest = hmac.new(settings.JWT_KEY.encode(), b"line-visitor:" + line_user_id.encode(), "sha256")
    return UUID(bytes=digest.digest()[:16])


def _record(
    visitor: UUID,
    flow_id: UUID,
    event: str,
    step: str | None = None,
    props: dict[str, str] | None = None,
) -> None:
    events.record(
        event,
        category="flow",
        user_id=visitor,
        flow=FLOW,
        flow_id=flow_id,
        step=step,
        channel="line",
        props=props,
    )


async def _start(visitor: UUID, line_user_id: str) -> UUID:
    flow_id = uuid4()
    name = await client.display_name(line_user_id)
    _record(visitor, flow_id, "flow_started", props={"line_name": name} if name else None)
    return flow_id


async def _open_attempt(visitor: UUID) -> UUID | None:
    async with async_session_maker() as session:
        return await db.system.open_flow_of(session, visitor, FLOW)


async def followed(line_user_id: str) -> None:
    """They added the bot: a new attempt."""
    visitor = visitor_id(line_user_id)
    flow_id = await _start(visitor, line_user_id)
    _record(visitor, flow_id, "step_entered", "added_bot")


async def seen(line_user_id: str, *, step: str | None = None) -> UUID:
    """They wrote to the bot, or opened the link page (`step`), still not
    linked. Starts an attempt when none is open (they added the bot before it
    was recorded). Returns the visitor id."""
    visitor = visitor_id(line_user_id)
    try:
        flow_id = await _open_attempt(visitor)
        if flow_id is None:
            flow_id = await _start(visitor, line_user_id)
        if step:
            _record(visitor, flow_id, "step_entered", step)
        else:
            _record(visitor, flow_id, "message_before_linking")
    except Exception:
        logger.exception("Could not record a LINE visitor")
    return visitor


async def linked(line_user_id: str, user_id: UUID) -> None:
    """The LINE account now has an account: the attempt is finished, and what
    was recorded for the visitor becomes the account's."""
    visitor = visitor_id(line_user_id)
    try:
        flow_id = await _open_attempt(visitor)
        async with async_session_maker() as session:
            await db.system.give_events_to(session, visitor, user_id)
            await session.commit()
        if flow_id is not None:
            events.record(
                "flow_completed",
                category="flow",
                user_id=user_id,
                flow=FLOW,
                flow_id=flow_id,
                channel="line",
            )
    except Exception:
        logger.exception("Could not finish a LINE visitor's attempt")
