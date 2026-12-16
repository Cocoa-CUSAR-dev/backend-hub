"""System-log rules without a database: what ingest keeps, live statuses,
run colours, setting checks and permissions."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from src.actor import Actor
from src.db.system import FlowRunRow, LiveRow
from src.exceptions import Forbidden, Invalid
from src.system_log import service, tracking
from src.system_log.schemas import EventIn, EventsIn

NOW = datetime(2026, 12, 13, 5, 0, tzinfo=UTC)
ME = uuid4()
SETTINGS = tracking.parse(
    {
        "tracking.flows": {
            "fill_form": {"on": True},
            "login": {"on": True},
            "register": {"on": True},
        },
        "live.stuck_after_sec": 90,
        "live.lost_after_sec": 90,
    },
    version=12,
)


def _actor(perms: frozenset[str] = frozenset(), user_id: UUID = ME) -> Actor:
    return Actor(user_id, frozenset({"farmer"}), perms, "api")


def _event(**values: Any) -> EventIn:
    base: dict[str, Any] = {
        "event_uuid": uuid4(),
        "category": "flow",
        "event": "step_entered",
        "channel": "mobile",
        "flow": "fill_form",
        "flow_id": uuid4(),
    }
    return EventIn(**{**base, **values})


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def insert(_session: Any, batch: list[dict[str, Any]]) -> None:
        rows.extend(batch)

    monkeypatch.setattr(service.tracking, "current", AsyncMock(return_value=SETTINGS))
    monkeypatch.setattr(service.db.system, "insert_events", insert)
    monkeypatch.setattr(service, "transaction", _no_transaction)
    return rows


class _no_transaction:
    def __init__(self, _session: Any) -> None:
        pass

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_: Any) -> None:
        return None


# ---------------------------------------------------------------- ingest


async def test_signed_in_events_are_the_callers_whatever_the_body_says(
    stored: list[dict[str, Any]],
) -> None:
    result = await service.ingest(None, _actor(), EventsIn(events=[_event()], queued=4))  # type: ignore[arg-type]

    assert result.accepted == 1 and result.config_version == 12
    assert stored[0]["user_id"] == ME
    assert stored[0]["props"] == {"queued": 4}


async def test_before_sign_in_only_register_login_and_auth_events_are_kept(
    stored: list[dict[str, Any]],
) -> None:
    batch = EventsIn(
        events=[
            _event(flow="login"),
            _event(flow="register"),
            _event(flow=None, flow_id=None, category="auth", event="screen_viewed"),
            _event(flow="fill_form"),
        ]
    )

    result = await service.ingest(None, None, batch)  # type: ignore[arg-type]

    assert result.accepted == 3
    assert {row["flow"] for row in stored} == {"login", "register", None}
    assert all(row["user_id"] is None for row in stored)


async def test_events_of_a_flow_that_is_off_are_accepted_but_not_stored(
    stored: list[dict[str, Any]],
) -> None:
    result = await service.ingest(
        None,  # type: ignore[arg-type]
        _actor(),
        EventsIn(events=[_event(flow="create_form")]),
    )

    assert result.accepted == 0 and stored == []


def test_a_flow_event_must_carry_its_attempt() -> None:
    with pytest.raises(ValueError):
        _event(flow_id=None)


def test_a_batch_has_at_most_100_events() -> None:
    with pytest.raises(ValueError):
        EventsIn(events=[_event() for _ in range(101)])


def test_event_names_are_snake_case() -> None:
    with pytest.raises(ValueError):
        _event(event="Record Harvest")


# ---------------------------------------------------------------- live


def _live(**values: Any) -> LiveRow:
    base: dict[str, Any] = {
        "user_id": uuid4(),
        "last_seen_at": NOW - timedelta(seconds=10),
        "last_event": "step_entered",
        "channel": "mobile",
        "flow": "fill_form",
        "flow_id": uuid4(),
        "step": "question:weight",
        "step_entered_at": NOW - timedelta(seconds=20),
        "trouble_on_step": 0,
        "test_group": None,
    }
    return LiveRow(**{**base, **values})


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (_live(), "working"),
        (_live(step_entered_at=NOW - timedelta(seconds=120)), "stuck"),
        (_live(trouble_on_step=3), "stuck"),
        (_live(last_event="heartbeat", last_seen_at=NOW - timedelta(seconds=100)), "lost"),
        (_live(last_event="app_paused", last_seen_at=NOW - timedelta(minutes=5)), "away"),
        (_live(last_event="flow_completed"), "done"),
        (_live(last_event="flow_abandoned"), "idle"),
        (_live(flow=None, flow_id=None, last_event="role_added"), "idle"),
    ],
)
def test_live_status(row: LiveRow, expected: str) -> None:
    assert service.status_of(row, SETTINGS, NOW) == expected


def _run(**values: Any) -> FlowRunRow:
    base: dict[str, Any] = {
        "flow_id": uuid4(),
        "flow": "fill_form",
        "user_id": ME,
        "test_group": None,
        "channel": "mobile",
        "form_id": None,
        "started_at": NOW,
        "last_event_at": NOW,
        "outcome": "completed",
        "last_step": None,
        "active_seconds": 60.0,
        "invalid_count": 0,
        "back_count": 0,
        "error_count": 0,
        "paused_count": 0,
    }
    return FlowRunRow(**{**base, **values})


def test_run_colours() -> None:
    assert service.run_health(_run(outcome="abandoned")) == "red"
    assert service.run_health(_run(invalid_count=2)) == "amber"
    assert service.run_health(_run(paused_count=1, outcome="open")) == "amber"
    assert service.run_health(_run()) == "green"


def test_no_groups_ticked_means_everyone() -> None:
    assert service._in_groups("A", None)
    assert service._in_groups(None, {"NONE"})
    assert not service._in_groups(None, {"A"})


# ---------------------------------------------------------------- permissions and settings


@pytest.mark.parametrize(
    "call",
    [
        lambda a: service.live(None, a, None),
        lambda a: service.health(None, a),
        lambda a: service.person_events_today(None, a, ME),
        lambda a: service.flow_run_events(None, a, uuid4()),
        lambda a: service.flow_runs(
            None, a, flow=None, since=None, until=None, user_id=None, groups=None
        ),
        lambda a: service.get_config(None, a),
        lambda a: service.app_log(None, a, since=None, severity="warn", request_id=None),
        lambda a: service.set_config(None, a, "log.level", "info"),
    ],
)
async def test_reads_and_settings_need_their_permission(call: Any) -> None:
    with pytest.raises(Forbidden):
        await call(_actor())


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("log.level", "loud"),
        ("tracking.flows", {"fill_form": True}),
        ("tracking.audience", "A"),
        ("test.form", "some-form"),
        ("test.form", {"form_id": "not-a-uuid", "field": "test_code"}),
        ("test.form", {"form_id": str(uuid4()), "field": " "}),
    ],
)
async def test_settings_that_would_silently_switch_tracking_off_are_refused(
    key: str, value: Any
) -> None:
    admin = _actor(frozenset({service.UPDATE_CONFIG}))

    with pytest.raises(Invalid):
        await service.set_config(None, admin, key, value)  # type: ignore[arg-type]


async def test_app_log_refuses_an_unknown_severity() -> None:
    admin = _actor(frozenset({service.READ_APP_LOG}))

    with pytest.raises(Invalid):
        await service.app_log(None, admin, since=None, severity="loud", request_id=None)  # type: ignore[arg-type]


async def test_app_log_reads_that_severity_and_worse_and_links_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.db.system import AppLogRow

    flow_id = uuid4()
    row = AppLogRow(
        app_log_id=1,
        ts=NOW,
        severity="error",
        source="backend",
        module="src.x",
        message="boom",
        request_id="req-1",
        user_id=None,
        sentry_event_id="abc",
        props={},
    )
    reads = AsyncMock(return_value=[row])
    monkeypatch.setattr(service.db.system, "app_logs", reads)
    monkeypatch.setattr(service.db.system, "events_of_request", AsyncMock(return_value=[flow_id]))
    admin = _actor(frozenset({service.READ_APP_LOG}))

    [out] = await service.app_log(None, admin, since=None, severity="warn", request_id=None)  # type: ignore[arg-type]

    assert sorted(reads.await_args.kwargs["severities"]) == ["error", "warn"]
    assert out.flow_ids == [flow_id]
