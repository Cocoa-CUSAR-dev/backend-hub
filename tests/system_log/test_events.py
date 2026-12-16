"""Backend-made events: collected per request, written after the response,
and never able to fail the request."""

import logging
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import AsyncClient

from src.system_log import events


@pytest.fixture
def flushed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[Any], list[Any]]]:
    calls: list[tuple[list[Any], list[Any]]] = []

    async def fake_flush(event_rows: list[Any], app_rows: list[Any]) -> None:
        calls.append((list(event_rows), list(app_rows)))

    monkeypatch.setattr(events, "_flush", fake_flush)
    return calls


def test_record_outside_a_request_is_dropped_quietly() -> None:
    events.record("role_added", category="account")  # no error, nothing kept


async def test_collecting_writes_what_was_recorded_when_the_block_ends(
    flushed: list[tuple[list[Any], list[Any]]],
) -> None:
    user = uuid4()
    async with events.collecting():
        events.record("role_added", category="account", user_id=user, props={"role": "farmer"})

    [(rows, _)] = flushed
    assert [(r["event"], r["user_id"], r["props"], r["channel"]) for r in rows] == [
        ("role_added", user, {"role": "farmer"}, "backend")
    ]


async def test_complete_flow_needs_an_attempt_to_close(
    flushed: list[tuple[list[Any], list[Any]]],
) -> None:
    flow_id = uuid4()
    async with events.collecting():
        events.complete_flow("fill_form", user_id=None)
        async with events.flow_scope(flow_id, "line"):
            events.complete_flow("fill_form", user_id=None)

    [(rows, _)] = flushed
    assert [(r["event"], r["flow_id"], r["channel"]) for r in rows] == [
        ("flow_completed", flow_id, "line")
    ]


def test_a_flow_event_without_its_attempt_is_kept_as_a_plain_event() -> None:
    pending: list[dict[str, Any]] = []
    token = events._events.set(pending)
    try:
        events.record("step_entered", category="flow", flow="fill_form")
    finally:
        events._events.reset(token)

    assert pending[0]["flow"] is None and pending[0]["flow_id"] is None


async def test_a_request_hands_its_events_and_headers_to_the_writer(
    client: AsyncClient,
    flushed: list[tuple[list[Any], list[Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real login route, with the service's database calls faked: a
    wrong password is recorded with the app and attempt from the headers."""
    from src.auth import service as auth_service

    monkeypatch.setattr(auth_service.attempts, "check", AsyncMock())
    monkeypatch.setattr(auth_service.attempts, "record", AsyncMock())
    monkeypatch.setattr(auth_service.db.auth, "user_by_login", AsyncMock(return_value=None))
    flow_id = uuid4()

    response = await client.post(
        "/api/v1/auth/login",
        json={"username": "nobody", "password": "wrong-password-1"},
        headers={"X-Flow-Id": str(flow_id), "X-Client": "mobile"},
    )

    assert response.status_code == 401
    [(rows, _)] = flushed
    assert [(r["event"], r["channel"], r["props"]) for r in rows] == [
        ("login_failed", "mobile", {"reason": "unknown_login"})
    ]
    assert "nobody" not in str(rows)


async def test_nothing_is_written_for_a_request_that_recorded_nothing(
    client: AsyncClient, flushed: list[tuple[list[Any], list[Any]]]
) -> None:
    await client.get("/health")

    assert flushed == []


async def test_warnings_become_app_log_rows_but_info_does_not(
    flushed: list[tuple[list[Any], list[Any]]],
) -> None:
    """Uses the handler src/main.py puts on the root logger."""
    assert any(isinstance(h, events.AppLogHandler) for h in logging.getLogger().handlers)
    log = logging.getLogger("src.tasks.something")
    async with events.collecting():
        log.info("fine")
        log.warning("disk %s", "almost full")
        logging.getLogger("src.system_log.events").warning("would loop")

    [(_, app_rows)] = flushed
    assert [(r["severity"], r["module"], r["message"]) for r in app_rows] == [
        ("warn", "src.tasks.something", "disk almost full")
    ]


async def test_a_failed_write_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_session() -> Any:
        raise RuntimeError("database is down")

    monkeypatch.setattr(events, "async_session_maker", broken_session)

    await events.write_events([{"event": "x"}])  # logged, not raised


async def test_a_line_chat_is_its_own_fill_form_attempt(
    flushed: list[tuple[list[Any], list[Any]]],
) -> None:
    from types import SimpleNamespace

    from src.chat import service as chat

    conversation = SimpleNamespace(conversation_id=uuid4(), user_id=uuid4(), task_form_id=uuid4())
    async with events.collecting():
        chat._log(conversation, "step_entered", step="question:weight")  # type: ignore[arg-type]

    [(rows, _)] = flushed
    [row] = rows
    assert (row["flow"], row["flow_id"], row["channel"], row["form_id"], row["step"]) == (
        "fill_form",
        conversation.conversation_id,
        "line",
        conversation.task_form_id,
        "question:weight",
    )
