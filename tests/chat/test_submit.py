"""src/chat/submit.py: the chat saves a confirmed answer through the same
function the mobile app's POST /tasks calls, in-process, in the caller's
session and without committing (docs-and-plan#368).

The answer's rules (validation, handler table, permission) are
tests/db/test_answers.py's job; these tests are about the hand-over. That a
confirm uses one connection is tests/integration/test_confirm_one_connection.py.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.actor import Actor
from src.chat.submit import submit_task
from src.exceptions import Forbidden, HandlerNotSupported, Invalid
from src.system_log import events
from src.tasks.schemas import TaskSubmission

USER_ID = uuid.uuid4()
TASK_ID = uuid.uuid4()
ANSWER = {"farm_id": str(uuid.uuid4()), "note": "ใส่ปุ๋ย"}


def _submission() -> TaskSubmission:
    return TaskSubmission(user_id=str(USER_ID), task_id=str(TASK_ID), answer=ANSWER)


@pytest.fixture
def service():  # type: ignore[no-untyped-def]
    actor = Actor(user_id=USER_ID, roles=frozenset({"farmer"}), perms=frozenset(), channel="line")
    with (
        patch("src.chat.submit.load_actor", AsyncMock(return_value=actor)) as load_actor,
        patch("src.chat.submit.answers.submit", AsyncMock()) as submit,
    ):
        yield MagicMock(actor=actor, load_actor=load_actor, submit=submit)


async def test_saves_the_answer_as_the_person_who_gave_it(service) -> None:  # type: ignore[no-untyped-def]
    session = MagicMock(name="callers_session")

    await submit_task(_submission(), session=session)

    # The person, loaded with their roles and permissions, on the LINE channel:
    service.load_actor.assert_awaited_once_with(session, USER_ID, "line")
    # ... then the app's own function, with real ids (not the strings the chat holds):
    service.submit.assert_awaited_once_with(session, service.actor, TASK_ID, ANSWER, commit=False)


async def test_leaves_committing_to_the_caller(service) -> None:  # type: ignore[no-untyped-def]
    """confirm_conversation holds a row lock on this session; a commit would
    release it and let a second confirm save the same rows again."""
    session = MagicMock(commit=AsyncMock())

    await submit_task(_submission(), session=session)

    session.commit.assert_not_awaited()
    assert service.submit.await_args.kwargs == {"commit": False}


async def test_the_save_belongs_to_the_conversations_flow(service) -> None:  # type: ignore[no-untyped-def]
    """The events the save records (answer submitted, ...) are part of the
    chat's fill_form attempt, whose id is the conversation's, and carry the
    LINE channel -- and only while this save runs."""
    seen: dict[str, object] = {}

    async def record(*_: object, **__: object) -> None:
        seen["flow_id"] = events._flow_id.get()
        seen["channel"] = events._client.get()

    service.submit.side_effect = record
    conversation_id = uuid.uuid4()

    await submit_task(_submission(), session=MagicMock(), flow_id=conversation_id)

    assert seen == {"flow_id": conversation_id, "channel": "line"}
    assert events._flow_id.get() is None
    assert events._client.get() is None


@pytest.mark.parametrize(
    "refusal",
    [
        HandlerNotSupported("Form type 'x' can't be saved automatically yet"),
        Forbidden("Missing permission create:response:own"),
        Invalid("ข้อมูลไม่ผ่านการตรวจสอบ", fields={"weight": "must be a number"}),
    ],
    ids=lambda e: type(e).__name__,
)
async def test_a_refusal_reaches_the_conversation_unchanged(service, refusal) -> None:  # type: ignore[no-untyped-def]
    """The conversation tells HandlerNotSupported (permanent) from anything
    else (retry) by type, so the service's error must not be wrapped."""
    service.submit.side_effect = refusal

    with pytest.raises(type(refusal)) as raised:
        await submit_task(_submission(), session=MagicMock())

    assert raised.value is refusal
