"""Settings, the app log and the event log (database V41).

Owns:
    system.config
    system.app_log
    system.event_log
    system.user_test_group
    system.live_now
    system.flow_run
    system.flow_step

The last four are views over the tables above (and form.response, for the
test group); they are read here only.

All SQL for these tables lives in this file and nowhere else (CONVENTIONS.md §2).
Other code calls the functions here.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, text
from sqlalchemy.ext.asyncio import AsyncSession

# ---------------------------------------------------------------- config


async def config(session: AsyncSession) -> tuple[dict[str, Any], int]:
    """Every setting, and the version number that changes whenever one does."""
    rows = (await session.execute(text("SELECT key, value FROM system.config"))).all()
    version = (
        await session.execute(text("SELECT last_value FROM system.config_version_seq"))
    ).scalar_one()
    return {row.key: row.value for row in rows}, int(version)


async def config_value(session: AsyncSession, key: str) -> Any:
    """One setting as it is now, not through the cache; None if missing."""
    return (
        await session.execute(
            text("SELECT value FROM system.config WHERE key = :key"), {"key": key}
        )
    ).scalar_one_or_none()


async def set_config(session: AsyncSession, key: str, value: Any, updated_by: UUID | None) -> bool:
    """Change one existing setting. False when there is no such key."""
    result = await session.execute(
        text(
            "UPDATE system.config SET value = CAST(:value AS jsonb), updated_by = :by "
            "WHERE key = :key"
        ),
        {"key": key, "value": json.dumps(value), "by": updated_by},
    )
    return bool(cast(CursorResult[Any], result).rowcount)


# ---------------------------------------------------------------- writes


_EVENT_COLUMNS = (
    "event_uuid",
    "ts",
    "client_ts",
    "severity",
    "category",
    "event",
    "channel",
    "user_id",
    "role",
    "flow",
    "flow_id",
    "step",
    "seq",
    "form_id",
    "request_id",
    "session_id",
    "app_version",
)


async def insert_events(session: AsyncSession, rows: Sequence[dict[str, Any]]) -> None:
    """Write events in one batch. A row whose event_uuid is already stored
    (an app retrying a send) is skipped, not an error."""
    if not rows:
        return
    columns = ", ".join((*_EVENT_COLUMNS, "props"))
    params = ", ".join((*(f":{c}" for c in _EVENT_COLUMNS), "CAST(:props AS jsonb)"))
    await session.execute(
        text(
            f"INSERT INTO system.event_log ({columns}) VALUES ({params}) "
            "ON CONFLICT (event_uuid) DO NOTHING"
        ),
        [
            {**{c: row.get(c) for c in _EVENT_COLUMNS}, "props": json.dumps(row.get("props") or {})}
            for row in rows
        ],
    )


async def open_flow_of(session: AsyncSession, user_id: UUID, flow: str) -> UUID | None:
    """This person's latest attempt at `flow`, unless it has ended."""
    row = (
        await session.execute(
            text(
                "SELECT flow_id, "
                "bool_or(event IN ('flow_completed', 'flow_abandoned')) AS ended "
                "FROM system.event_log WHERE user_id = :uid AND flow = :flow "
                "GROUP BY flow_id ORDER BY max(ts) DESC LIMIT 1"
            ),
            {"uid": user_id, "flow": flow},
        )
    ).first()
    return None if row is None or row.ended else cast(UUID, row.flow_id)


async def has_events(session: AsyncSession, user_id: UUID, flow: str) -> bool:
    return (
        await session.execute(
            text("SELECT 1 FROM system.event_log WHERE user_id = :uid AND flow = :flow LIMIT 1"),
            {"uid": user_id, "flow": flow},
        )
    ).first() is not None


async def line_names(session: AsyncSession, visitors: Sequence[UUID]) -> dict[UUID, str]:
    """LINE name of each of these people who has no account yet."""
    if not visitors:
        return {}
    rows = await session.execute(
        text(
            "SELECT DISTINCT ON (user_id) user_id, props ->> 'line_name' AS name "
            "FROM system.event_log WHERE user_id = ANY(:ids) AND props ? 'line_name' "
            "ORDER BY user_id, ts DESC"
        ),
        {"ids": list(visitors)},
    )
    return {row.user_id: row.name for row in rows}


async def give_events_to(session: AsyncSession, visitor: UUID, user_id: UUID) -> None:
    """A visitor turned out to be this person: their events become theirs,
    and the LINE name that stood in for an account is dropped."""
    await session.execute(
        text(
            "UPDATE system.event_log SET user_id = :uid, props = props - 'line_name' "
            "WHERE user_id = :visitor"
        ),
        {"uid": user_id, "visitor": visitor},
    )


async def insert_app_logs(session: AsyncSession, rows: Sequence[dict[str, Any]]) -> None:
    if not rows:
        return
    await session.execute(
        text(
            "INSERT INTO system.app_log "
            "(ts, severity, source, module, message, request_id, user_id, sentry_event_id, props) "
            "VALUES (:ts, :severity, :source, :module, :message, :request_id, :user_id, "
            ":sentry_event_id, CAST(:props AS jsonb))"
        ),
        [{**row, "props": json.dumps(row.get("props") or {})} for row in rows],
    )


async def delete_events_before(
    session: AsyncSession, before: datetime, severity: str | None = None
) -> int:
    """Clean-up: drop events older than `before` (only of one severity if given)."""
    result = await session.execute(
        text(
            "DELETE FROM system.event_log WHERE ts < :before "
            "AND (CAST(:severity AS varchar) IS NULL OR severity = :severity)"
        ),
        {"before": before, "severity": severity},
    )
    return int(cast(CursorResult[Any], result).rowcount or 0)


async def delete_app_logs_before(session: AsyncSession, before: datetime) -> int:
    result = await session.execute(
        text("DELETE FROM system.app_log WHERE ts < :before"), {"before": before}
    )
    return int(cast(CursorResult[Any], result).rowcount or 0)


# ---------------------------------------------------------------- reads


async def test_groups(session: AsyncSession, user_ids: Sequence[UUID]) -> dict[UUID, str]:
    """Test group of each of these users that has one."""
    if not user_ids:
        return {}
    rows = (
        await session.execute(
            text(
                "SELECT user_id, test_group FROM system.user_test_group WHERE user_id = ANY(:ids)"
            ),
            {"ids": list(user_ids)},
        )
    ).all()
    return {row.user_id: row.test_group for row in rows}


@dataclass(frozen=True, slots=True)
class LiveRow:
    user_id: UUID
    last_seen_at: datetime
    last_event: str
    channel: str
    flow: str | None
    flow_id: UUID | None
    step: str | None
    step_entered_at: datetime | None
    trouble_on_step: int
    test_group: str | None


async def live_now(session: AsyncSession) -> list[LiveRow]:
    """Everyone heard from in the last 30 minutes, newest first."""
    rows = (
        await session.execute(
            text(
                "SELECT l.user_id, l.last_seen_at, l.last_event, l.channel, "
                "l.flow, l.flow_id, l.step, l.step_entered_at, l.trouble_on_step, l.test_group "
                "FROM system.live_now l "
                "ORDER BY l.last_seen_at DESC"
            )
        )
    ).all()
    return [LiveRow(**row._mapping) for row in rows]


@dataclass(frozen=True, slots=True)
class EventRow:
    event_id: int
    ts: datetime
    client_ts: datetime | None
    severity: str
    category: str
    event: str
    channel: str
    flow: str | None
    flow_id: UUID | None
    step: str | None
    form_id: UUID | None
    session_id: str | None
    props: dict[str, Any]


_EVENT_READ = (
    "SELECT event_id, ts, client_ts, severity, category, event, channel, flow, flow_id, "
    "step, form_id, session_id, props FROM system.event_log "
)


async def user_events_since(
    session: AsyncSession, user_id: UUID, since: datetime, limit: int
) -> list[EventRow]:
    """One person's events from `since`, newest first."""
    rows = (
        await session.execute(
            text(
                _EVENT_READ + "WHERE user_id = :uid AND ts >= :since "
                "ORDER BY at DESC, seq DESC NULLS LAST LIMIT :n"
            ),
            {"uid": user_id, "since": since, "n": limit},
        )
    ).all()
    return [EventRow(**row._mapping) for row in rows]


async def flow_events(session: AsyncSession, flow_id: UUID) -> list[EventRow]:
    """One attempt's events, in the order they happened."""
    rows = (
        await session.execute(
            text(_EVENT_READ + "WHERE flow_id = :fid ORDER BY at, seq NULLS FIRST"),
            {"fid": flow_id},
        )
    ).all()
    return [EventRow(**row._mapping) for row in rows]


@dataclass(frozen=True, slots=True)
class FlowRunRow:
    flow_id: UUID
    flow: str
    user_id: UUID | None
    test_group: str | None
    channel: str
    form_id: UUID | None
    started_at: datetime
    last_event_at: datetime
    outcome: str
    last_step: str | None
    active_seconds: float
    invalid_count: int
    back_count: int
    error_count: int
    paused_count: int


async def flow_runs(
    session: AsyncSession,
    *,
    since: datetime,
    until: datetime,
    flow: str | None,
    user_id: UUID | None,
    limit: int,
) -> list[FlowRunRow]:
    """Attempts started in [since, until), newest first."""
    rows = (
        await session.execute(
            text(
                "SELECT r.flow_id, r.flow, r.user_id, g.test_group, r.channel, "
                "r.form_id, r.started_at, r.last_event_at, r.outcome, r.last_step, "
                "extract(epoch FROM r.active_time)::float AS active_seconds, "
                "r.invalid_count, r.back_count, r.error_count, r.paused_count "
                "FROM system.flow_run r "
                "LEFT JOIN system.user_test_group g ON g.user_id = r.user_id "
                "WHERE r.started_at >= :since AND r.started_at < :until "
                "AND (CAST(:flow AS varchar) IS NULL OR r.flow = :flow) "
                "AND (CAST(:uid AS uuid) IS NULL OR r.user_id = :uid) "
                "ORDER BY r.started_at DESC LIMIT :n"
            ),
            {"since": since, "until": until, "flow": flow, "uid": user_id, "n": limit},
        )
    ).all()
    return [FlowRunRow(**row._mapping) for row in rows]


@dataclass(frozen=True, slots=True)
class OpenFlowRow:
    flow_id: UUID
    flow: str
    user_id: UUID | None
    channel: str
    last_step: str | None


async def open_flows_quiet_since(session: AsyncSession, before: datetime) -> list[OpenFlowRow]:
    """Attempts with no end event whose last event is older than `before`.

    Reads event_log directly rather than flow_run, so only attempts touched
    in the last day are scanned (the ts index), not every attempt ever.
    """
    rows = (
        await session.execute(
            text(
                "SELECT flow_id, min(flow) AS flow, "
                "(array_agg(user_id ORDER BY at DESC, seq DESC) "
                "FILTER (WHERE user_id IS NOT NULL))[1] AS user_id, "
                "(array_agg(channel ORDER BY at, seq))[1] AS channel, "
                "(array_agg(step ORDER BY at DESC, seq DESC) FILTER (WHERE step IS NOT NULL))[1] "
                "AS last_step "
                "FROM system.event_log "
                "WHERE flow_id IS NOT NULL "
                "AND ts > CAST(:before AS timestamptz) - interval '1 day' "
                "GROUP BY flow_id "
                "HAVING max(ts) < :before "
                "AND NOT bool_or(event IN ('flow_completed', 'flow_abandoned'))"
            ),
            {"before": before},
        )
    ).all()
    return [OpenFlowRow(**row._mapping) for row in rows]


@dataclass(frozen=True, slots=True)
class AppLogRow:
    app_log_id: int
    ts: datetime
    severity: str
    source: str
    module: str | None
    message: str
    request_id: str | None
    user_id: UUID | None
    sentry_event_id: str | None
    props: dict[str, Any]


async def app_logs(
    session: AsyncSession,
    *,
    since: datetime,
    severities: Sequence[str],
    request_id: str | None,
    limit: int,
) -> list[AppLogRow]:
    """App-log rows from `since`, newest first."""
    rows = (
        await session.execute(
            text(
                "SELECT app_log_id, ts, severity, source, module, message, request_id, "
                "user_id, sentry_event_id, props FROM system.app_log "
                "WHERE ts >= :since AND severity = ANY(:sev) "
                "AND (CAST(:rid AS varchar) IS NULL OR request_id = :rid) "
                "ORDER BY ts DESC LIMIT :n"
            ),
            {"since": since, "sev": list(severities), "rid": request_id, "n": limit},
        )
    ).all()
    return [AppLogRow(**row._mapping) for row in rows]


async def events_of_request(session: AsyncSession, request_id: str) -> list[UUID]:
    """Attempts that had an event in this request, to go from an error to
    what the person was doing."""
    rows = (
        await session.execute(
            text(
                "SELECT DISTINCT flow_id FROM system.event_log "
                "WHERE request_id = :rid AND flow_id IS NOT NULL"
            ),
            {"rid": request_id},
        )
    ).scalars()
    return list(rows)


@dataclass(frozen=True, slots=True)
class HealthRow:
    last_event_by_channel: dict[str, datetime]
    events_per_minute: list[int]
    app_errors_last_hour: int
    app_warnings_last_hour: int
    devices_waiting: int


async def health(session: AsyncSession, now: datetime) -> HealthRow:
    """Is logging working: last event per channel, events per minute over the
    last 15 minutes (oldest first), app-log problems in the last hour, and
    events still queued on devices (each device's latest report)."""
    last = (
        await session.execute(
            text(
                "SELECT channel, max(ts) AS ts FROM system.event_log "
                "WHERE ts > CAST(:now AS timestamptz) - interval '1 day' GROUP BY channel"
            ),
            {"now": now},
        )
    ).all()
    per_minute = (
        await session.execute(
            text(
                "SELECT count(e.event_id) FROM generate_series(0, 14) AS m(i) "
                "LEFT JOIN system.event_log e "
                "ON e.ts >= CAST(:now AS timestamptz) - (m.i + 1) * interval '1 minute' "
                "AND e.ts < CAST(:now AS timestamptz) - m.i * interval '1 minute' "
                "GROUP BY m.i ORDER BY m.i DESC"
            ),
            {"now": now},
        )
    ).scalars()
    problems = (
        await session.execute(
            text(
                "SELECT count(*) FILTER (WHERE severity = 'error') AS errors, "
                "count(*) FILTER (WHERE severity = 'warn') AS warnings "
                "FROM system.app_log WHERE ts > CAST(:now AS timestamptz) - interval '1 hour'"
            ),
            {"now": now},
        )
    ).one()
    waiting = (
        await session.execute(
            text(
                "SELECT coalesce(sum(q), 0) FROM ("
                "SELECT DISTINCT ON (user_id) (props ->> 'queued')::int AS q "
                "FROM system.event_log "
                "WHERE ts > CAST(:now AS timestamptz) - interval '30 minutes' AND props ? 'queued' "
                "ORDER BY user_id, ts DESC) latest"
            ),
            {"now": now},
        )
    ).scalar_one()
    return HealthRow(
        last_event_by_channel={row.channel: row.ts for row in last},
        events_per_minute=[int(n) for n in per_minute],
        app_errors_last_hour=int(problems.errors),
        app_warnings_last_hour=int(problems.warnings),
        devices_waiting=int(waiting),
    )
