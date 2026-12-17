"""docs-and-plan#368: a confirm uses one database connection, not two.

confirm_conversation holds the conversation's row lock on its connection
while it saves the answer. Saving used to open a second connection from the
pool (and, for a multi-choice answer, a third to record each saved row), so
with more confirms in flight than the pool holds (5 + 10 overflow), every one
held its first connection and waited for a second until the pool timed out:
the answer was not saved. The LINE load test lost 13-14 answers of 30 that
way.

Real Postgres, and the real chat.submit.submit_task: the connections are the
point. Only the service that writes the answer is stubbed.
"""

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import respx
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.database import engine
from tests.integration.test_multi_choice_flow import _seed, _send_postback, _start_at_plot_question
from tests.integration.test_multi_choice_review_fixes import (
    _mock_form,
    _park_at_confirmation,
    _status,
)


@contextmanager
def _most_connections_at_once() -> Iterator[list[int]]:
    """The largest number of pool connections checked out at the same time."""
    out, most = [0], [0]

    def checkout(*_: Any) -> None:
        out[0] += 1
        most[0] = max(most[0], out[0])

    def checkin(*_: Any) -> None:
        out[0] -= 1

    event.listen(engine.sync_engine, "checkout", checkout)
    event.listen(engine.sync_engine, "checkin", checkin)
    try:
        yield most
    finally:
        event.remove(engine.sync_engine, "checkout", checkout)
        event.remove(engine.sync_engine, "checkin", checkin)


async def _park_single_answer(db_session: AsyncSession, fixture: Any) -> uuid.UUID:
    """A single-submit conversation on the summary, one plot chosen."""
    conversation_id = await _start_at_plot_question(db_session, fixture)
    answer = {"text": "แปลง A", "value": str(fixture.plot_ids[0])}
    await db_session.execute(
        text(
            "INSERT INTO chat.conversation_answer (conversation_id, question_id, answer, source) "
            "VALUES (:cid, :qid, CAST(:answer AS jsonb), 'guided_flow')"
        ),
        {"cid": conversation_id, "qid": fixture.plot_question_id, "answer": json.dumps(answer)},
    )
    await db_session.execute(
        text("UPDATE chat.conversation SET current_question_id = NULL WHERE conversation_id = :c"),
        {"c": conversation_id},
    )
    await db_session.commit()
    return conversation_id


@pytest.mark.parametrize("multiple", [False, True], ids=["one answer", "three plots ticked"])
async def test_a_confirm_takes_one_connection(
    db_session: AsyncSession, client: AsyncClient, multiple: bool
) -> None:
    fixture = await _seed(db_session, is_multiple_submit=multiple)
    if multiple:
        conversation_id = await _park_at_confirmation(db_session, fixture)
    else:
        conversation_id = await _park_single_answer(db_session, fixture)
    saved = AsyncMock()

    with (
        respx.mock,
        patch("src.chat.submit.answers.submit", new=saved),
        patch("src.chat.router.generate_diary", new=AsyncMock(return_value="ไดอารี่")),
        patch("src.chat.router.push_flex", new=AsyncMock()),
        patch("src.chat.router.mint_sso_token", new=AsyncMock(return_value="token")),
        _most_connections_at_once() as most,
    ):
        _mock_form(fixture)
        await _send_postback(
            client, line_user_id=fixture.line_user_id, data=f"confirm:{conversation_id}"
        )

    assert saved.await_count == (3 if multiple else 1)
    assert await _status(db_session, conversation_id) == "completed"
    assert most[0] == 1, f"{most[0]} connections at once"


async def test_a_failed_row_keeps_the_rows_saved_before_it(
    db_session: AsyncSession, client: AsyncClient
) -> None:
    """The plots saved before a failure stay saved, and so does the record of
    them, so tapping ยืนยัน again sends only the rest."""
    fixture = await _seed(db_session)
    conversation_id = await _park_at_confirmation(db_session, fixture)
    saved = AsyncMock(side_effect=[None, RuntimeError("refused"), None])

    with (
        respx.mock,
        patch("src.chat.submit.answers.submit", new=saved),
        patch("src.chat.router.generate_diary", new=AsyncMock(return_value="ไดอารี่")),
        patch("src.chat.router.push_flex", new=AsyncMock()),
        patch("src.chat.router.mint_sso_token", new=AsyncMock(return_value="token")),
    ):
        _mock_form(fixture)
        await _send_postback(
            client, line_user_id=fixture.line_user_id, data=f"confirm:{conversation_id}"
        )
        recorded = await db_session.execute(
            text(
                "SELECT answer FROM chat.conversation_answer"
                " WHERE conversation_id = :c AND question_id = :q"
            ),
            {"c": conversation_id, "q": fixture.plot_question_id},
        )
        assert recorded.scalar_one()["submitted"] == [str(fixture.plot_ids[0])]
        assert await _status(db_session, conversation_id) == "active"

        saved.reset_mock(side_effect=True)
        await _send_postback(
            client, line_user_id=fixture.line_user_id, data=f"confirm:{conversation_id}"
        )

    sent = [call.args[3]["plot_id"] for call in saved.await_args_list]
    assert sent == [str(plot_id) for plot_id in fixture.plot_ids[1:]]
    assert await _status(db_session, conversation_id) == "completed"
