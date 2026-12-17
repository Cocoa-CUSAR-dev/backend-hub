"""docs-and-plan#371: LINE redelivers an event with the same webhookEventId
when it got no timely answer. Handled again, a farmer's text answer was taken
a second time, as the answer to the next question. A redelivery is skipped,
also when both copies arrive at once (two Vercel instances).

Real Postgres: the record of handled events has to be shared by instances.
"""

import asyncio
import json
import uuid
from unittest.mock import AsyncMock, patch

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from tests.integration.helpers import build_text_message_event, serve_form, sign_signature
from tests.integration.test_multi_choice_flow import _seed, _start_at_plot_question


def _redelivered(body: bytes) -> bytes:
    """The same event again, as LINE redelivers it: same webhookEventId, a
    fresh reply token, isRedelivery set."""
    payload = json.loads(body)
    event = payload["events"][0]
    event["replyToken"] = str(uuid.uuid4())
    event["deliveryContext"] = {"isRedelivery": True}
    return json.dumps(payload).encode()


async def _post(client: AsyncClient, body: bytes) -> None:
    response = await client.post(
        "/line/webhook",
        content=body,
        headers={"X-Line-Signature": sign_signature(body, settings.LINE_CHANNEL_SECRET)},
    )
    assert response.status_code == 200


async def _answers(db_session: AsyncSession, conversation_id: uuid.UUID) -> int:
    rows = await db_session.execute(
        text("SELECT count(*) FROM chat.conversation_answer WHERE conversation_id = :c"),
        {"c": conversation_id},
    )
    return int(rows.scalar_one())


async def test_a_redelivered_answer_is_not_taken_again(
    db_session: AsyncSession, client: AsyncClient
) -> None:
    fixture = await _seed(db_session)
    conversation_id = await _start_at_plot_question(db_session, fixture)
    serve_form(fixture.task_form_id, fixture.form_response)
    before = await _answers(db_session, conversation_id)
    body = build_text_message_event(line_user_id=fixture.line_user_id, text_content="แปลง A")

    with patch(
        "src.line.client.AsyncMessagingApi.reply_message", new_callable=AsyncMock
    ) as reply_message:
        await _post(client, body)
        await _post(client, _redelivered(body))

    assert reply_message.await_count == 1
    assert await _answers(db_session, conversation_id) == before + 1


async def test_two_copies_at_once_are_handled_once(
    db_session: AsyncSession, client: AsyncClient
) -> None:
    fixture = await _seed(db_session)
    body = build_text_message_event(line_user_id=fixture.line_user_id, text_content="สวัสดี")

    with patch(
        "src.line.client.AsyncMessagingApi.reply_message", new_callable=AsyncMock
    ) as reply_message:
        await asyncio.gather(_post(client, body), _post(client, _redelivered(body)))

    assert reply_message.await_count == 1


async def test_different_events_are_all_handled(
    db_session: AsyncSession, client: AsyncClient
) -> None:
    fixture = await _seed(db_session)

    with patch(
        "src.line.client.AsyncMessagingApi.reply_message", new_callable=AsyncMock
    ) as reply_message:
        for word in ("สวัสดี", "สวัสดี"):
            await _post(
                client,
                build_text_message_event(line_user_id=fixture.line_user_id, text_content=word),
            )

    assert reply_message.await_count == 2


async def test_without_the_record_the_event_is_still_handled(
    db_session: AsyncSession, client: AsyncClient
) -> None:
    """Deployed before database V40, or the database refused: the event is
    handled anyway rather than dropped."""
    fixture = await _seed(db_session)
    body = build_text_message_event(line_user_id=fixture.line_user_id, text_content="สวัสดี")

    with (
        patch("src.db.chat.claim_webhook_event", AsyncMock(side_effect=RuntimeError("no table"))),
        patch(
            "src.line.client.AsyncMessagingApi.reply_message", new_callable=AsyncMock
        ) as reply_message,
    ):
        await _post(client, body)

    assert reply_message.await_count == 1
