"""db.system against real Postgres (database V41, copied into
tests/resources/schema.sql)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src import db

NOW = datetime.now(UTC)


def _event(
    event: str, ago: int, flow_id: UUID | None, user_id: UUID, **values: Any
) -> dict[str, Any]:
    return {
        "event_uuid": uuid4(),
        "ts": NOW - timedelta(seconds=ago),
        "severity": "info",
        "category": "flow",
        "event": event,
        "channel": "mobile",
        "user_id": user_id,
        "flow": "fill_form" if flow_id else None,
        "flow_id": flow_id,
        **values,
    }


async def _attempt(session: AsyncSession) -> tuple[UUID, UUID]:
    """Started 300 s ago; two wrong answers on weight; a minute away; saved."""
    flow_id, user_id = uuid4(), uuid4()
    await db.system.insert_events(
        session,
        [
            _event("flow_started", 300, flow_id, user_id, seq=1),
            _event("step_entered", 290, flow_id, user_id, step="question:weight", seq=2),
            _event("validation_failed", 250, flow_id, user_id, step="question:weight", seq=3),
            _event("validation_failed", 240, flow_id, user_id, step="question:weight", seq=4),
            _event("app_paused", 230, flow_id, user_id, seq=5),
            _event("app_resumed", 170, flow_id, user_id, seq=6),
            _event("step_entered", 150, flow_id, user_id, step="question:grade", seq=7),
            _event("flow_completed", 120, flow_id, user_id, seq=8),
        ],
    )
    return flow_id, user_id


async def test_config_starts_with_every_flow_off(db_session: AsyncSession) -> None:
    values, version = await db.system.config(db_session)

    assert values["tracking.audience"] == "all"
    assert not any(tick["on"] for tick in values["tracking.flows"].values())
    assert version >= len(values)


async def test_changing_a_setting_bumps_the_version(db_session: AsyncSession) -> None:
    _, before = await db.system.config(db_session)

    assert await db.system.set_config(db_session, "log.level", "debug", None)
    assert not await db.system.set_config(db_session, "no.such.key", 1, None)
    values, after = await db.system.config(db_session)

    assert values["log.level"] == "debug" and after > before


async def test_a_retried_event_is_stored_once(db_session: AsyncSession) -> None:
    row = _event("role_added", 0, None, uuid4(), category="account")
    await db.system.insert_events(db_session, [row])
    await db.system.insert_events(db_session, [row])

    count = (
        await db_session.execute(
            text("SELECT count(*) FROM system.event_log WHERE event_uuid = :u"),
            {"u": row["event_uuid"]},
        )
    ).scalar()
    assert count == 1


async def test_an_attempt_is_timed_without_the_time_away(db_session: AsyncSession) -> None:
    flow_id, user_id = await _attempt(db_session)

    [run] = await db.system.flow_runs(
        db_session,
        since=NOW - timedelta(hours=1),
        until=NOW + timedelta(minutes=1),
        flow="fill_form",
        user_id=user_id,
        limit=10,
    )
    events = await db.system.flow_events(db_session, flow_id)

    assert (run.outcome, run.invalid_count, run.paused_count) == ("completed", 2, 1)
    assert run.active_seconds == 120  # 180 s in all, 60 s of it away
    assert [e.event for e in events][0] == "flow_started"
    assert events[-1].event == "flow_completed"


async def test_live_now_shows_the_step_and_its_trouble(db_session: AsyncSession) -> None:
    flow_id, user_id = uuid4(), uuid4()
    await db.system.insert_events(
        db_session,
        [
            _event("step_entered", 60, flow_id, user_id, step="question:weight"),
            _event("validation_failed", 40, flow_id, user_id, step="question:weight"),
            _event("back_pressed", 30, flow_id, user_id, step="question:weight"),
        ],
    )

    [row] = [r for r in await db.system.live_now(db_session) if r.user_id == user_id]

    assert (row.step, row.trouble_on_step, row.last_event) == ("question:weight", 2, "back_pressed")


async def test_only_quiet_open_attempts_are_found_for_closing(db_session: AsyncSession) -> None:
    await _attempt(db_session)  # completed: never closed again
    quiet, busy, user = uuid4(), uuid4(), uuid4()
    await db.system.insert_events(
        db_session,
        [
            _event("step_entered", 3600, quiet, user, step="question:photo"),
            _event("step_entered", 30, busy, user, step="question:photo"),
        ],
    )

    found = await db.system.open_flows_quiet_since(db_session, NOW - timedelta(minutes=30))

    ours = [(f.flow_id, f.last_step) for f in found if f.user_id == user]
    assert ours == [(quiet, "question:photo")]


async def test_old_rows_are_pruned_and_debug_goes_first(db_session: AsyncSession) -> None:
    user = uuid4()
    await db.system.insert_events(
        db_session,
        [
            _event("debug_thing", 20 * 86400, None, user, severity="debug"),
            _event("old_info", 20 * 86400, None, user),
        ],
    )

    assert await db.system.delete_events_before(db_session, NOW - timedelta(days=14), "debug") == 1
    assert await db.system.delete_events_before(db_session, NOW - timedelta(days=30)) == 0


async def test_health_counts_recent_events_and_waiting_ones(db_session: AsyncSession) -> None:
    user = uuid4()
    await db.system.insert_events(
        db_session,
        [
            _event("heartbeat", 30, None, user, props={"queued": 6}),
            _event("heartbeat", 90, None, user, props={"queued": 2}),
        ],
    )
    await db.system.insert_app_logs(
        db_session,
        [
            {
                "ts": NOW,
                "severity": "error",
                "source": "backend",
                "module": "src.x",
                "message": "boom",
                "request_id": None,
                "user_id": None,
                "sentry_event_id": None,
            }
        ],
    )

    health = await db.system.health(db_session, NOW)

    assert len(health.events_per_minute) == 15
    # Other suites may have written events in the same minutes; ours are two.
    assert sum(health.events_per_minute) >= 2
    assert health.devices_waiting == 6  # latest report only
    assert health.app_errors_last_hour >= 1
    assert "mobile" in health.last_event_by_channel


async def test_app_log_reads_by_severity_and_finds_the_attempts_of_a_request(
    db_session: AsyncSession,
) -> None:
    request_id = f"req-{uuid4()}"
    flow_id, user = uuid4(), uuid4()
    base = {"source": "backend", "module": "src.x", "user_id": None, "sentry_event_id": None}
    await db.system.insert_app_logs(
        db_session,
        [
            {**base, "ts": NOW, "severity": "error", "message": "boom", "request_id": request_id},
            {**base, "ts": NOW, "severity": "warn", "message": "slow", "request_id": request_id},
        ],
    )
    await db.system.insert_events(
        db_session, [_event("step_entered", 0, flow_id, user, request_id=request_id)]
    )

    errors = await db.system.app_logs(
        db_session,
        since=NOW - timedelta(minutes=1),
        severities=["error"],
        request_id=request_id,
        limit=10,
    )

    assert [r.message for r in errors] == ["boom"]
    assert await db.system.events_of_request(db_session, request_id) == [flow_id]
