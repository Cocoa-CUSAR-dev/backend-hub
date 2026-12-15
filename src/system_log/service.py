"""System log rules: taking events from the apps, the live and analysis
reads, the settings, and the two clean-up jobs.

The status a person shows on the live page (tracking-plan.md §5.3) is
decided here, from their last event and the live.* settings, not stored.
"""

from datetime import datetime, time, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

from src import clock, db
from src.actor import Actor, require
from src.database import Session, async_session_maker, transaction
from src.exceptions import Invalid, NotFound
from src.request_id import get_request_id
from src.system_log import events, line_join, tracking
from src.system_log.schemas import (
    AppLogOut,
    ConfigOut,
    EventOut,
    EventsAcceptedOut,
    EventsIn,
    FlowRunOut,
    FlowTickOut,
    HealthOut,
    LiveOut,
    LivePersonOut,
    PublicConfigOut,
    Status,
)

READ_EVENTS = "read:event_log:all"
READ_APP_LOG = "read:app_log:all"
APP_LOG_LIMIT = 500
UPDATE_CONFIG = "update:system_config:all"
#: The code a new researcher signs up with (src/me); "" = no self sign-up.
RESEARCHER_CODE = "signup.researcher_code"

#: Before sign-in, only these flows can be recorded.
_ANONYMOUS_FLOWS = frozenset({"register", "login"})
_END_EVENTS = frozenset({"flow_completed", "flow_abandoned"})
#: "No group yet" in the group filter.
NO_GROUP = "NONE"
PERSON_EVENTS_LIMIT = 500
FLOW_RUNS_LIMIT = 500


# ---------------------------------------------------------------- ingest


async def ingest(session: Session, actor: Actor | None, batch: EventsIn) -> EventsAcceptedOut:
    """Store a batch from an app. Signed in: every event is the caller's,
    whatever the body says. Not signed in: only register and login flow
    events and auth events are taken; the rest are dropped."""
    settings = await tracking.current(session)
    now = clock.utc_now()
    user_id = actor.user_id if actor else None
    rows: list[dict[str, Any]] = []
    for item in batch.events:
        if actor is None and not (
            item.flow in _ANONYMOUS_FLOWS or (item.flow is None and item.category == "auth")
        ):
            continue
        rows.append(
            {
                **item.model_dump(),
                "ts": now,
                "user_id": user_id,
                "role": events.role_text(actor.roles) if actor else None,
                "request_id": get_request_id() or None,
            }
        )
    if rows and batch.queued:
        rows[-1]["props"] = {**rows[-1]["props"], "queued": batch.queued}

    groups: dict[UUID, str] = {}
    if settings.wants_groups() and user_id is not None:
        groups = await db.system.test_groups(session, [user_id])
    group = groups.get(user_id) if user_id else None
    allowed = [row for row in rows if settings.allows(row, group, now)]
    # Someone who came from LINE and has no account yet: their sign-up shows
    # as the same person who added the bot. Only for an id the bot has seen.
    if (
        actor is None
        and batch.visitor_id
        and allowed
        and await db.system.has_events(session, batch.visitor_id, line_join.FLOW)
    ):
        for row in allowed:
            row["user_id"] = batch.visitor_id
    async with transaction(session):
        await db.system.insert_events(session, allowed)
    return EventsAcceptedOut(accepted=len(allowed), config_version=settings.version)


# ---------------------------------------------------------------- settings


async def public_config(session: Session) -> PublicConfigOut:
    """What the apps need; no permission, since the login screens need it too."""
    settings = await tracking.current(session)
    return PublicConfigOut(
        config_version=settings.version,
        log_level=settings.log_level,  # type: ignore[arg-type]
        flows={
            name: FlowTickOut(
                on=tick.active(clock.utc_now()),
                detail=tick.detail,
                until=tick.until,
                forms=sorted(tick.forms, key=str) if tick.forms is not None else None,
            )
            for name, tick in settings.flows.items()
        },
        posthog_replay=settings.posthog_replay,
    )


async def get_config(session: Session, actor: Actor) -> ConfigOut:
    require(actor, UPDATE_CONFIG)
    values, version = await db.system.config(session)
    return ConfigOut(config_version=version, values=values)


async def set_config(session: Session, actor: Actor, key: str, value: Any) -> ConfigOut:
    """Change one setting. Only keys V41 created can be changed."""
    require(actor, UPDATE_CONFIG)
    _check_value(key, value)
    async with transaction(session):
        if not await db.system.set_config(session, key, value, actor.user_id):
            raise NotFound(f"No setting called {key}")
    tracking.forget()
    values, version = await db.system.config(session)
    return ConfigOut(config_version=version, values=values)


def _check_value(key: str, value: Any) -> None:
    """Catch the mistakes that would silently switch tracking off."""
    if key == "log.level" and value not in tracking.LEVELS:
        raise Invalid(fields={"value": "Use error, warn, info or debug"})
    if key == "tracking.flows" and not (
        isinstance(value, dict) and all(isinstance(t, dict) for t in value.values())
    ):
        raise Invalid(fields={"value": "Each flow needs {on, detail, until, forms}"})
    if key == "tracking.audience" and not (value == "all" or isinstance(value, list)):
        raise Invalid(fields={"value": 'Use "all" or a list of test groups'})
    if key == RESEARCHER_CODE and not (
        isinstance(value, str) and value == value.strip() and (not value or len(value) >= 8)
    ):
        raise Invalid(fields={"value": "Use at least 8 characters, or leave it empty"})
    if key == "test.form" and not _is_test_form(value):
        # A wrong shape here makes every test group vanish without an error.
        raise Invalid(fields={"value": "Use {form_id: <form uuid or null>, field: <question>}"})


def _is_test_form(value: Any) -> bool:
    if not isinstance(value, dict) or not isinstance(value.get("field"), str):
        return False
    form_id = value.get("form_id")
    if form_id is None:
        return True
    try:
        UUID(str(form_id))
    except ValueError:
        return False
    return bool(value["field"].strip())


# ---------------------------------------------------------------- live


def status_of(row: db.system.LiveRow, settings: tracking.Tracking, now: datetime) -> Status:
    """Live status from the last thing heard (tracking-plan.md §5.3)."""
    if row.last_event == "app_paused":
        return "away"
    if row.flow_id is None:
        return "idle"
    if row.last_event == "flow_completed":
        return "done"
    if row.last_event == "flow_abandoned":
        return "idle"
    if (now - row.last_seen_at).total_seconds() > settings.lost_after_sec:
        return "lost"
    if row.trouble_on_step >= 3:
        return "stuck"
    if (
        row.step_entered_at
        and (now - row.step_entered_at).total_seconds() > settings.stuck_after_sec
    ):
        return "stuck"
    return "working"


_ORDER: dict[str, int] = {"stuck": 0, "lost": 1, "working": 2, "away": 3, "done": 4, "idle": 5}


def _in_groups(group: str | None, groups: set[str] | None) -> bool:
    """No groups ticked = everyone."""
    return not groups or (group or NO_GROUP) in groups


async def live(session: Session, actor: Actor, groups: list[str] | None) -> LiveOut:
    require(actor, READ_EVENTS)
    settings = await tracking.current(session)
    now = clock.utc_now()
    wanted = {g.upper() for g in groups} if groups else None
    rows = [r for r in await db.system.live_now(session) if _in_groups(r.test_group, wanted)]
    names = await db.auth.usernames(session, [r.user_id for r in rows])
    line_names = await db.system.line_names(
        session, [r.user_id for r in rows if r.user_id not in names]
    )
    people = []
    for row in rows:
        people.append(
            LivePersonOut(
                user_id=row.user_id,
                username=names.get(row.user_id),
                line_name=line_names.get(row.user_id),
                test_group=row.test_group,
                status=status_of(row, settings, now),
                channel=row.channel,
                flow=row.flow,
                flow_id=row.flow_id,
                step=row.step,
                seconds_on_step=int((now - row.step_entered_at).total_seconds())
                if row.step_entered_at
                else None,
                seconds_since_heard=int((now - row.last_seen_at).total_seconds()),
                trouble_on_step=row.trouble_on_step,
                last_event=row.last_event,
            )
        )
    people.sort(key=lambda p: (_ORDER[p.status], -p.seconds_on_step if p.seconds_on_step else 0))
    counts = {status: 0 for status in _ORDER}
    for person in people:
        counts[person.status] += 1
    return LiveOut(counts=counts, people=people)


async def person_events_today(session: Session, actor: Actor, user_id: UUID) -> list[EventOut]:
    """One person's entries since midnight, Bangkok time, newest first."""
    require(actor, READ_EVENTS)
    midnight = datetime.combine(clock.bangkok_today(), time(), tzinfo=clock.BANGKOK)
    rows = await db.system.user_events_since(session, user_id, midnight, PERSON_EVENTS_LIMIT)
    return [EventOut(**_fields(row)) for row in rows]


async def health(session: Session, actor: Actor) -> HealthOut:
    require(actor, READ_EVENTS)
    settings = await tracking.current(session)
    now = clock.utc_now()
    row = await db.system.health(session, now)
    return HealthOut(
        last_event_by_channel=row.last_event_by_channel,
        events_per_minute=row.events_per_minute,
        app_errors_last_hour=row.app_errors_last_hour,
        app_warnings_last_hour=row.app_warnings_last_hour,
        devices_waiting=row.devices_waiting,
        collecting=sorted(name for name, tick in settings.flows.items() if tick.active(now)),
    )


# ---------------------------------------------------------------- app log


async def app_log(
    session: Session,
    actor: Actor,
    *,
    since: datetime | None,
    severity: str,
    request_id: str | None,
) -> list[AppLogOut]:
    """Warnings and errors (default: the last 24 hours, warn and above),
    newest first. Each row lists the attempts that were in the same request,
    so the analysis page can open what the person was doing."""
    require(actor, READ_APP_LOG)
    if severity not in tracking.LEVELS:
        raise Invalid(fields={"severity": "Use error, warn, info or debug"})
    floor = tracking.LEVELS[severity]
    severities = [name for name, level in tracking.LEVELS.items() if level >= floor]
    since = since or clock.utc_now() - timedelta(days=1)
    rows = await db.system.app_logs(
        session, since=since, severities=severities, request_id=request_id, limit=APP_LOG_LIMIT
    )
    flows: dict[str, list[UUID]] = {}
    for rid in {row.request_id for row in rows if row.request_id}:
        flows[rid] = await db.system.events_of_request(session, rid)
    return [AppLogOut(**_fields(row), flow_ids=flows.get(row.request_id or "", [])) for row in rows]


# ---------------------------------------------------------------- analysis


def run_health(row: db.system.FlowRunRow) -> Literal["red", "amber", "green"]:
    """Red: gave up. Amber: finished or still going, but had trouble. Green: smooth."""
    if row.outcome == "abandoned":
        return "red"
    if row.invalid_count or row.back_count or row.error_count or row.paused_count:
        return "amber"
    return "green"


async def flow_runs(
    session: Session,
    actor: Actor,
    *,
    flow: str | None,
    since: datetime | None,
    until: datetime | None,
    user_id: UUID | None,
    groups: list[str] | None,
) -> list[FlowRunOut]:
    """Attempts in a time range (default: the last 7 days), newest first."""
    require(actor, READ_EVENTS)
    until = until or clock.utc_now()
    since = since or until - timedelta(days=7)
    if since >= until:
        raise Invalid(fields={"since": "since must be before until"})
    wanted = {g.upper() for g in groups} if groups else None
    rows = await db.system.flow_runs(
        session, since=since, until=until, flow=flow, user_id=user_id, limit=FLOW_RUNS_LIMIT
    )
    rows = [row for row in rows if _in_groups(row.test_group, wanted)]
    names = await db.auth.usernames(session, [r.user_id for r in rows if r.user_id])
    line_names = await db.system.line_names(
        session, [r.user_id for r in rows if r.user_id and r.user_id not in names]
    )
    return [
        FlowRunOut(
            **_fields(row),
            username=names.get(row.user_id) if row.user_id else None,
            line_name=line_names.get(row.user_id) if row.user_id else None,
            health=run_health(row),
        )
        for row in rows
    ]


async def flow_run_events(session: Session, actor: Actor, flow_id: UUID) -> list[EventOut]:
    """One attempt, start to finish."""
    require(actor, READ_EVENTS)
    rows = await db.system.flow_events(session, flow_id)
    if not rows:
        raise NotFound("No such attempt")
    return [EventOut(**_fields(row)) for row in rows]


def _fields(row: Any) -> dict[str, Any]:
    return {name: getattr(row, name) for name in row.__slots__}


# ---------------------------------------------------------------- jobs


async def abandon_quiet_flows() -> int:
    """Close attempts nobody has touched for tracking.abandon_after_min, as
    `flow_abandoned` (reason: timeout), so they stop showing as open."""
    async with async_session_maker() as session:
        settings = await tracking.current(session)
        before = clock.utc_now() - timedelta(minutes=settings.abandon_after_min)
        quiet = await db.system.open_flows_quiet_since(session, before)
        now = clock.utc_now()
        rows = [
            {
                "event_uuid": uuid4(),
                "ts": now,
                "severity": "info",
                "category": "flow",
                "event": "flow_abandoned",
                "channel": run.channel,
                "user_id": run.user_id,
                "flow": run.flow,
                "flow_id": run.flow_id,
                "step": run.last_step,
                "props": {"reason": "timeout", "quiet_minutes": settings.abandon_after_min},
            }
            for run in quiet
        ]
        async with transaction(session):
            await db.system.insert_events(session, rows)
    return len(rows)


async def prune_logs() -> int:
    """Delete rows past log.retention_days: debug events first, then the rest."""
    async with async_session_maker() as session:
        settings = await tracking.current(session)
        now = clock.utc_now()
        days = {"app_log": 90, "event_log": 180, "debug": 14, **settings.retention}
        async with transaction(session):
            removed = await db.system.delete_events_before(
                session, now - timedelta(days=days["debug"]), severity="debug"
            )
            removed += await db.system.delete_events_before(
                session, now - timedelta(days=days["event_log"])
            )
            removed += await db.system.delete_app_logs_before(
                session, now - timedelta(days=days["app_log"])
            )
    return removed
