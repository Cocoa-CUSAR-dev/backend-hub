"""Recording events and app-log rows from backend code, without slowing the
request down or ever failing it.

`record(...)` only appends a row to a list kept for the current request.
`system_log_middleware` writes that list in one batch after the response
has been sent (a Starlette background task, which on Vercel still runs
inside the same invocation). Code that runs outside a request (the LINE
reply work, cron jobs) wraps itself in `async with collecting():`, which
writes when the block ends.

Anything that goes wrong while writing is logged to stdout (Vercel Logs)
and dropped: the user's request has already succeeded by then.

The middleware also reads two headers the apps send:
    X-Flow-Id  the attempt the request belongs to (tracking-plan.md §3)
    X-Client   "mobile" or "web", so backend-made events carry the channel
"""

import contextvars
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import sentry_sdk
from starlette.requests import Request
from starlette.responses import Response

from src import clock, db
from src.database import async_session_maker
from src.request_id import get_request_id
from src.system_log import tracking

logger = logging.getLogger(__name__)

FLOW_ID_HEADER = "X-Flow-Id"
CLIENT_HEADER = "X-Client"
CLIENTS = frozenset({"mobile", "web"})

_flow_id: contextvars.ContextVar[UUID | None] = contextvars.ContextVar("flow_id", default=None)
_client: contextvars.ContextVar[str | None] = contextvars.ContextVar("client", default=None)
_events: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "pending_events", default=None
)
_app_logs: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "pending_app_logs", default=None
)


def current_flow_id() -> UUID | None:
    return _flow_id.get()


def current_channel(default: str = "backend") -> str:
    """The app that sent this request, or `default` when it didn't say."""
    return _client.get() or default


def record(
    event: str,
    *,
    category: str,
    user_id: UUID | None = None,
    roles: frozenset[str] | None = None,
    flow: str | None = None,
    flow_id: UUID | None = None,
    step: str | None = None,
    form_id: UUID | None = None,
    channel: str | None = None,
    severity: str = "info",
    props: dict[str, Any] | None = None,
) -> None:
    """Queue one backend-made event. Settings are checked when it is written,
    so calling this for a flow that is switched off costs nothing but a list
    append. Outside a request or collecting() block it is dropped."""
    pending = _events.get()
    if pending is None:
        return
    if flow is not None and flow_id is None:
        flow = None  # a flow event needs its attempt; keep it as a plain event
    pending.append(
        {
            "event_uuid": uuid4(),
            "ts": clock.utc_now(),
            "client_ts": None,
            "severity": severity,
            "category": category,
            "event": event,
            "channel": channel or current_channel(),
            "user_id": user_id,
            "role": role_text(roles),
            "flow": flow,
            "flow_id": flow_id if flow else None,
            "step": step,
            "seq": None,
            "form_id": form_id,
            "request_id": get_request_id() or None,
            "session_id": None,
            "app_version": None,
            "props": props or {},
        }
    )


def complete_flow(
    flow: str,
    *,
    user_id: UUID | None,
    roles: frozenset[str] | None = None,
    form_id: UUID | None = None,
    channel: str | None = None,
    props: dict[str, Any] | None = None,
) -> None:
    """`flow_completed` for the attempt named by X-Flow-Id (or by
    flow_scope()). Nothing when the app didn't say which attempt this is."""
    flow_id = current_flow_id()
    if flow_id is None:
        return
    record(
        "flow_completed",
        category="flow",
        user_id=user_id,
        roles=roles,
        flow=flow,
        flow_id=flow_id,
        form_id=form_id,
        channel=channel,
        props=props,
    )


def role_text(roles: frozenset[str] | None) -> str | None:
    return ",".join(sorted(roles))[:32] if roles else None


async def write_events(rows: list[dict[str, Any]]) -> None:
    """Check the rows against the settings and store the ones allowed, in
    one batch and in a session of their own."""
    if not rows:
        return
    try:
        async with async_session_maker() as session:
            settings = await tracking.current(session)
            groups: dict[UUID, str] = {}
            if settings.wants_groups():
                ids = {row["user_id"] for row in rows if row.get("user_id")}
                groups = await db.system.test_groups(session, list(ids))
            now = clock.utc_now()
            allowed = [
                row
                for row in rows
                if settings.allows(
                    row, groups.get(row["user_id"]) if row.get("user_id") else None, now
                )
            ]
            await db.system.insert_events(session, allowed)
            await session.commit()
    except Exception:
        logger.exception("Could not write %d event(s) to system.event_log", len(rows))


async def _write_app_logs(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    try:
        async with async_session_maker() as session:
            settings = await tracking.current(session)
            kept = [row for row in rows if settings.level_ok(row["severity"])]
            await db.system.insert_app_logs(session, kept)
            await session.commit()
    except Exception:
        # Not logger.exception: that would come back here as another row.
        logger.warning("Could not write %d row(s) to system.app_log", len(rows), exc_info=True)


async def _flush(events: list[dict[str, Any]], app_logs: list[dict[str, Any]]) -> None:
    await write_events(list(events))
    await _write_app_logs(list(app_logs))


@asynccontextmanager
async def collecting() -> AsyncIterator[None]:
    """Collect what is recorded inside the block and write it at the end.
    For work outside an HTTP request, or that must not wait for one."""
    events: list[dict[str, Any]] = []
    app_logs: list[dict[str, Any]] = []
    tokens = (_events.set(events), _app_logs.set(app_logs))
    try:
        yield
    finally:
        _events.reset(tokens[0])
        _app_logs.reset(tokens[1])
        await _flush(events, app_logs)


@asynccontextmanager
async def flow_scope(flow_id: UUID | None, channel: str | None = None) -> AsyncIterator[None]:
    """Treat the block as part of this attempt, as X-Flow-Id would; LINE uses
    the conversation id, since a chat has no header to send."""
    tokens = (_flow_id.set(flow_id), _client.set(channel))
    try:
        yield
    finally:
        _flow_id.reset(tokens[0])
        _client.reset(tokens[1])


def _parse_flow_id(value: str) -> UUID | None:
    try:
        return UUID(value) if value else None
    except ValueError:
        return None


async def system_log_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    client = request.headers.get(CLIENT_HEADER, "").strip().lower()
    events: list[dict[str, Any]] = []
    app_logs: list[dict[str, Any]] = []
    tokens = (
        _flow_id.set(_parse_flow_id(request.headers.get(FLOW_ID_HEADER, "").strip())),
        _client.set(client if client in CLIENTS else None),
        _events.set(events),
        _app_logs.set(app_logs),
    )
    try:
        response = await call_next(request)
    finally:
        _flow_id.reset(tokens[0])
        _client.reset(tokens[1])
        _events.reset(tokens[2])
        _app_logs.reset(tokens[3])
    # Written before answering, not in a background task: on Vercel a
    # function is frozen as soon as it answers, so work left for afterwards
    # may never run (AGENTS.md). One INSERT, and only when there is something.
    if events or app_logs:
        await _flush(events, app_logs)
    return response


_SEVERITY = {logging.WARNING: "warn", logging.ERROR: "error", logging.CRITICAL: "error"}
#: Never turned into app_log rows: this module's own complaints (they would
#: loop) and the database driver's (they are about the write itself).
_SKIPPED_LOGGERS = ("src.system_log", "sqlalchemy", "asyncpg")


class AppLogHandler(logging.Handler):
    """Turns WARNING and above into system.app_log rows for the current
    request. Sentry keeps the stack trace; the row keeps the message, the
    request id and Sentry's event id so the two can be joined."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)

    def emit(self, record: logging.LogRecord) -> None:
        pending = _app_logs.get()
        if pending is None or record.name.startswith(_SKIPPED_LOGGERS):
            return
        try:
            pending.append(
                {
                    "ts": clock.utc_now(),
                    "severity": _SEVERITY.get(record.levelno, "error"),
                    "source": "backend",
                    "module": record.name[:128],
                    "message": record.getMessage()[:2000],
                    "request_id": get_request_id() or None,
                    "user_id": None,
                    "sentry_event_id": sentry_sdk.last_event_id(),
                    "props": {"exception": record.exc_info[0].__name__}
                    if record.exc_info and record.exc_info[0]
                    else {},
                }
            )
        except Exception:  # a log handler must never raise
            self.handleError(record)
