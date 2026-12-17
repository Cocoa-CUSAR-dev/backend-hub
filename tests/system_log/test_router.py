"""/api/v1/system-log routes reach the right service with the right caller.
The service is faked; its rules are in test_service.py."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import AsyncClient

from src.auth import tokens
from src.system_log import service
from src.system_log.schemas import EventsAcceptedOut, LiveOut

USER_ID = uuid4()


def _auth(perms: frozenset[str] = frozenset()) -> dict[str, str]:
    token = tokens.issue_access_token(USER_ID, "0812345678", frozenset({"farmer"}), perms)
    return {"Authorization": f"Bearer {token}"}


def _batch() -> dict[str, object]:
    return {
        "events": [
            {
                "event_uuid": str(uuid4()),
                "category": "flow",
                "event": "flow_started",
                "channel": "mobile",
                "flow": "login",
                "flow_id": str(uuid4()),
            }
        ],
        "queued": 0,
    }


@pytest.fixture
def ingest(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=EventsAcceptedOut(accepted=1, config_version=3))
    monkeypatch.setattr(service, "ingest", mock)
    return mock


async def test_events_can_be_sent_before_sign_in(client: AsyncClient, ingest: AsyncMock) -> None:
    response = await client.post("/api/v1/system-log/events", json=_batch())

    assert response.status_code == 202
    assert response.json() == {"accepted": 1, "config_version": 3}
    assert ingest.await_args.args[1] is None


async def test_a_signed_in_sender_is_passed_on(client: AsyncClient, ingest: AsyncMock) -> None:
    await client.post("/api/v1/system-log/events", json=_batch(), headers=_auth())

    assert ingest.await_args.args[1].user_id == USER_ID


async def test_a_bad_token_is_refused_not_treated_as_anonymous(
    client: AsyncClient, ingest: AsyncMock
) -> None:
    response = await client.post(
        "/api/v1/system-log/events",
        json=_batch(),
        headers={"Authorization": "Bearer not-a-token"},
    )

    assert response.status_code == 401
    ingest.assert_not_awaited()


async def test_a_malformed_batch_is_422(client: AsyncClient, ingest: AsyncMock) -> None:
    response = await client.post("/api/v1/system-log/events", json={"events": []})

    assert response.status_code == 422
    ingest.assert_not_awaited()


async def test_live_needs_sign_in_and_passes_the_groups(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = AsyncMock(return_value=LiveOut(counts={}, people=[]))
    monkeypatch.setattr(service, "live", live)

    assert (await client.get("/api/v1/system-log/live")).status_code == 401
    response = await client.get(
        "/api/v1/system-log/live?group=A&group=NONE",
        headers=_auth(frozenset({"read:event_log:all"})),
    )

    assert response.status_code == 200
    assert live.await_args.args[2] == ["A", "NONE"]
