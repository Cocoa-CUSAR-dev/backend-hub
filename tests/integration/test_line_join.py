"""A LINE user is logged from adding the bot to linking an account, as one
person (RUN_DB_TESTS=1). LINE's verify endpoint is mocked."""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src import db
from src.auth import service
from src.config import settings
from src.system_log import events, line_join, tracking
from tests.integration.auth_helpers import seed_user

LINE_ID = "Ujoin1"


@pytest.fixture
async def _tracked(db_session: AsyncSession) -> None:
    await db.system.set_config(
        db_session, "tracking.flows", {"line_join": {"on": True}, "register": {"on": True}}, None
    )
    await db_session.commit()
    tracking.forget()


async def _log_of(session: AsyncSession, user_id: object) -> list[tuple[str, str | None]]:
    rows = await session.execute(
        text("SELECT event, step FROM system.event_log WHERE user_id = :u ORDER BY event_id"),
        {"u": user_id},
    )
    return [(r.event, r.step) for r in rows]


async def test_from_adding_the_bot_to_linked(
    client: AsyncClient, db_session: AsyncSession, _tracked: None
) -> None:
    with patch("src.line.client.display_name", AsyncMock(return_value="สมชาย")):
        async with events.collecting():
            await line_join.followed(LINE_ID)
    visitor_uuid = line_join.visitor_id(LINE_ID)
    assert await db.system.line_names(db_session, [visitor_uuid]) == {visitor_uuid: "สมชาย"}
    async with events.collecting():
        await line_join.seen(LINE_ID)

    says = AsyncMock(return_value={"sub": LINE_ID, "name": "x"})
    with (
        patch.object(settings, "LINE_LOGIN_CHANNEL_IDS", ["1650000000"]),
        patch("src.line.liff.verify_id_token", says),
    ):
        refused = await client.post("/api/v1/auth/line/login", json={"id_token": "t"})
        assert refused.status_code == 403
        visitor = refused.json()["visitor_id"]
        assert visitor == str(line_join.visitor_id(LINE_ID)) and LINE_ID not in visitor

        started = {
            "event_uuid": str(uuid4()),
            "category": "flow",
            "event": "flow_started",
            "channel": "mobile",
            "flow": "register",
            "flow_id": str(uuid4()),
        }
        sent = await client.post(
            "/api/v1/system-log/events", json={"events": [started], "visitor_id": visitor}
        )
        assert sent.status_code == 202

        user_id = await seed_user(db_session, "0812000077", "secret1")
        linked = await client.post(
            "/api/v1/auth/line/link",
            json={"id_token": "t", "username": "0812000077", "password": "secret1"},
        )
        assert linked.status_code == 200

    log = await _log_of(db_session, user_id)
    assert log[:5] == [
        ("flow_started", None),
        ("step_entered", "added_bot"),
        ("message_before_linking", None),
        ("step_entered", "link_page"),
        ("flow_started", None),
    ]
    assert ("flow_completed", None) in log
    assert await _log_of(db_session, line_join.visitor_id(LINE_ID)) == []
    assert await db.system.line_names(db_session, [user_id]) == {}, "the LINE name is dropped"


async def test_an_unknown_visitor_id_is_not_trusted(
    client: AsyncClient, db_session: AsyncSession, _tracked: None
) -> None:
    someone = uuid4()
    body = {
        "events": [
            {
                "event_uuid": str(uuid4()),
                "category": "flow",
                "event": "flow_started",
                "channel": "mobile",
                "flow": "register",
                "flow_id": str(uuid4()),
            }
        ],
        "visitor_id": str(someone),
    }
    assert (await client.post("/api/v1/system-log/events", json=body)).status_code == 202
    assert await _log_of(db_session, someone) == []


async def test_the_link_from_the_chat_works_without_liff(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await seed_user(db_session, "0812000078", "secret1")
    with patch.object(settings, "LINE_LINK_URL", "https://app.example/liff-link"):
        url, token = service.line_link_url("Uchat1").split("#t=")
    assert url == "https://app.example/liff-link"

    login = {"id_token": token}
    assert (await client.post("/api/v1/auth/line/login", json=login)).status_code == 403
    link = {**login, "username": "0812000078", "password": "secret1"}
    assert (await client.post("/api/v1/auth/line/link", json=link)).status_code == 200
    assert await db.auth.user_id_for_line(db_session, "Uchat1")
    # A forwarded link must not open the account it linked, nor work as a token.
    assert (await client.post("/api/v1/auth/line/login", json=login)).status_code == 409
    me = await client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 401
