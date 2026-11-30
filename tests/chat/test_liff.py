"""docs-and-plan#176: the chatbot's LIFF to-do list.

Lower-layer conversation logic (find_resumable_conversation,
resume_conversation, start_conversation) is already covered by
tests/conversation/test_service.py -- these tests are about the wiring on
top: auth resolution, "pending" filtering, and that each branch of
start_task pushes the right thing (or nothing, correctly, for the
empty-parent-choices case) rather than re-proving those primitives.
"""

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from src.actor import Actor
from src.chat import liff as liff_tasks
from src.chat.constants import ActiveSubstate
from src.chat.service import Choice, ConversationReply
from src.config import settings
from src.database import get_session
from src.db.forms import TaskForm
from src.exceptions import InvalidLiffToken, LineAccountNotLinked, UpstreamServiceError
from src.main import app
from src.tasks.schemas import TaskOut

# Shaped like a real LIFF ID ("{channelId}-{randomId}", LINE's own format)
# so liff.channel_id_from_liff_id has something valid to split on. Scoped to
# this module (not conftest.py's global env vars) -- test_config.py asserts
# the real, unconfigured default is "".
_TEST_LIFF_ID = "1234567890-abcdefgh"


async def _no_db_session():
    yield None


@pytest.fixture(autouse=True)
def _liff_id_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LIFF_ID", _TEST_LIFF_ID)


def setup_function() -> None:
    app.dependency_overrides[get_session] = _no_db_session


def teardown_function() -> None:
    app.dependency_overrides.clear()


# --- resolve_liff_user -------------------------------------------------


async def test_resolve_liff_user_rejects_missing_authorization() -> None:
    with pytest.raises(InvalidLiffToken):
        await liff_tasks.resolve_liff_user(session=MagicMock(), authorization=None)


async def test_resolve_liff_user_rejects_non_bearer_authorization() -> None:
    with pytest.raises(InvalidLiffToken):
        await liff_tasks.resolve_liff_user(session=MagicMock(), authorization="Basic xyz")


async def test_resolve_liff_user_raises_not_linked_when_no_identity_row() -> None:
    with (
        patch(
            "src.chat.liff.liff.verify_id_token",
            AsyncMock(return_value={"sub": "Uabc"}),
        ),
        patch("src.db.auth.user_id_for_line", AsyncMock(return_value=None)),
        pytest.raises(LineAccountNotLinked),
    ):
        await liff_tasks.resolve_liff_user(session=MagicMock(), authorization="Bearer tok")


async def test_resolve_liff_user_returns_resolved_user_on_success() -> None:
    user_id = uuid4()
    with (
        patch(
            "src.chat.liff.liff.verify_id_token",
            AsyncMock(return_value={"sub": "Uabc"}),
        ),
        patch("src.db.auth.user_id_for_line", AsyncMock(return_value=user_id)),
    ):
        result = await liff_tasks.resolve_liff_user(session=MagicMock(), authorization="Bearer tok")

    assert result.user_id == user_id
    assert result.line_user_id == "Uabc"


async def test_resolve_liff_user_derives_channel_id_from_liff_id() -> None:
    verify_mock = AsyncMock(return_value={"sub": "Uabc"})
    with (
        patch("src.chat.liff.liff.verify_id_token", verify_mock),
        patch("src.db.auth.user_id_for_line", AsyncMock(return_value=uuid4())),
    ):
        await liff_tasks.resolve_liff_user(session=MagicMock(), authorization="Bearer tok")

    verify_mock.assert_awaited_once_with("tok", "1234567890")


# --- GET /line/liff/tasks -----------------------------------------------


def _task_item(task_id: UUID, handler: str | None, status: str, *, form: bool = True) -> TaskOut:
    return TaskOut(
        task_id=task_id,
        title="test task",
        description=None,
        open_at=None,
        close_at=None,
        task_form_id=uuid4() if form else None,
        handler=handler if form else None,
        is_multiple_submit=False,
        status=status,
    )


def _as_liff_user(user_id: UUID) -> None:
    app.dependency_overrides[liff_tasks.resolve_liff_user] = lambda: liff_tasks.ResolvedLiffUser(
        user_id=user_id, line_user_id="Uabc"
    )


def _liff_actor(user_id: UUID) -> Actor:
    return Actor(
        user_id=user_id,
        roles=frozenset({"farmer"}),
        perms=frozenset({"read:form:assigned", "read:response:own"}),
        channel="liff",
    )


async def test_list_pending_tasks_filters_out_completed(client: AsyncClient) -> None:
    pending = _task_item(uuid4(), "farm_activity", "NOT_STARTED")
    completed = _task_item(uuid4(), "harvest", "COMPLETED")
    user_id = uuid4()
    _as_liff_user(user_id)

    with (
        patch("src.chat.liff.load_actor", AsyncMock(return_value=_liff_actor(user_id))),
        patch("src.chat.liff.tasks_service.list_for", AsyncMock(return_value=[pending, completed])),
    ):
        resp = await client.get("/line/liff/tasks")

    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1
    assert body[0]["task_id"] == str(pending.task_id)


async def test_list_pending_tasks_keeps_everything_still_outstanding(client: AsyncClient) -> None:
    # docs-and-plan#177: "pending" means anything the farmer can still act
    # on. A multi-submit form with rows already in comes back from the service
    # as IN_PROGRESS, and an overdue task is still owed -- both stay, in the
    # service's order; only COMPLETED goes.
    user_id = uuid4()
    not_started = _task_item(uuid4(), "farm_activity", "NOT_STARTED")
    multi_submit_in_progress = _task_item(uuid4(), "harvest_grade", "IN_PROGRESS")
    done = _task_item(uuid4(), "harvest", "COMPLETED")
    overdue = _task_item(uuid4(), "fertilizer", "OVERDUE")
    _as_liff_user(user_id)
    actor = _liff_actor(user_id)
    list_for = AsyncMock(return_value=[not_started, multi_submit_in_progress, done, overdue])

    with (
        patch("src.chat.liff.load_actor", AsyncMock(return_value=actor)) as load,
        patch("src.chat.liff.tasks_service.list_for", list_for),
    ):
        resp = await client.get("/line/liff/tasks")

    assert resp.status_code == 200
    assert [(t["task_id"], t["status"]) for t in resp.json()] == [
        (str(not_started.task_id), "NOT_STARTED"),
        (str(multi_submit_in_progress.task_id), "IN_PROGRESS"),
        (str(overdue.task_id), "OVERDUE"),
    ]
    # Asked for this farmer's tasks, not anyone else's, as a LIFF caller.
    assert load.await_args.args[1:] == (user_id, "liff")
    assert list_for.await_args.args[1] is actor


async def test_list_pending_tasks_leaves_out_a_task_with_no_form(client: AsyncClient) -> None:
    with_form = _task_item(uuid4(), "harvest", "NOT_STARTED")
    without_form = _task_item(uuid4(), None, "NOT_STARTED", form=False)
    user_id = uuid4()
    _as_liff_user(user_id)

    with (
        patch("src.chat.liff.load_actor", AsyncMock(return_value=_liff_actor(user_id))),
        patch(
            "src.chat.liff.tasks_service.list_for",
            AsyncMock(return_value=[without_form, with_form]),
        ),
    ):
        resp = await client.get("/line/liff/tasks")

    assert [t["task_id"] for t in resp.json()] == [str(with_form.task_id)]


async def test_list_pending_tasks_reads_every_page(client: AsyncClient) -> None:
    first = [
        _task_item(uuid4(), "harvest", "COMPLETED"),
        _task_item(uuid4(), "harvest", "NOT_STARTED"),
    ]
    last = _task_item(uuid4(), "harvest", "OVERDUE")
    user_id = uuid4()
    _as_liff_user(user_id)
    list_for = AsyncMock(side_effect=[first, [last]])

    with (
        patch("src.chat.liff.tasks_service.MAX_PAGE_SIZE", 2),
        patch("src.chat.liff.load_actor", AsyncMock(return_value=_liff_actor(user_id))),
        patch("src.chat.liff.tasks_service.list_for", list_for),
    ):
        resp = await client.get("/line/liff/tasks")

    assert [t["task_id"] for t in resp.json()] == [str(first[1].task_id), str(last.task_id)]
    assert [call.kwargs["page"] for call in list_for.await_args_list] == [0, 1]


async def test_list_pending_tasks_is_empty_when_everything_is_done(client: AsyncClient) -> None:
    user_id = uuid4()
    _as_liff_user(user_id)

    with (
        patch("src.chat.liff.load_actor", AsyncMock(return_value=_liff_actor(user_id))),
        patch(
            "src.chat.liff.tasks_service.list_for",
            AsyncMock(return_value=[_task_item(uuid4(), "harvest", "COMPLETED")]),
        ),
    ):
        resp = await client.get("/line/liff/tasks")

    assert resp.status_code == 200
    assert resp.json() == []


async def test_list_pending_tasks_is_forbidden_without_a_role(client: AsyncClient) -> None:
    user_id = uuid4()
    _as_liff_user(user_id)
    nobody = Actor(user_id=user_id, roles=frozenset(), perms=frozenset(), channel="liff")

    with patch("src.chat.liff.load_actor", AsyncMock(return_value=nobody)):
        resp = await client.get("/line/liff/tasks")

    assert resp.status_code == 403


async def test_list_pending_tasks_requires_auth(client: AsyncClient) -> None:
    resp = await client.get("/line/liff/tasks")
    assert resp.status_code == 400


# --- POST /line/liff/tasks/{task_id}/start -------------------------------


@pytest.fixture(autouse=True)
def task_form() -> Iterator[TaskForm]:
    """The form the task really has, whatever the request body says: every
    start_task test sees a task assigned to the caller with this form."""
    form = TaskForm(
        form_id=uuid4(),
        task_id=uuid4(),
        handler="farm_activity",
        is_multiple_submit=False,
        version=1,
    )
    with patch("src.chat.liff._visible_task_form", AsyncMock(return_value=form)):
        yield form


def _override_liff_user(user_id: UUID) -> None:
    app.dependency_overrides[liff_tasks.resolve_liff_user] = lambda: liff_tasks.ResolvedLiffUser(
        user_id=user_id, line_user_id="Uabc"
    )


async def test_start_task_resumes_an_existing_conversation(client: AsyncClient) -> None:
    user_id = uuid4()
    task_id = uuid4()
    conversation = MagicMock(task_form_id=uuid4())
    reply = ConversationReply(
        conversation_id=uuid4(), substate=ActiveSubstate.AWAITING_INPUT, text="recap"
    )
    _override_liff_user(user_id)

    with (
        patch(
            "src.chat.liff.service.find_resumable_conversation",
            AsyncMock(return_value=conversation),
        ),
        patch("src.chat.liff.load_chat_form", AsyncMock(return_value=MagicMock())),
        patch(
            "src.chat.liff.service.resume_conversation", AsyncMock(return_value=reply)
        ) as resume_mock,
        patch("src.chat.liff.push_text", AsyncMock()) as push_text_mock,
    ):
        resp = await client.post(
            f"/line/liff/tasks/{task_id}/start",
            json={"task_form_id": str(uuid4()), "handler": "farm_activity"},
        )

    assert resp.status_code == 200
    assert resp.json() == {"pushed": True}
    resume_mock.assert_awaited_once()
    push_text_mock.assert_awaited_once_with("Uabc", "recap")


async def test_start_task_starts_fresh_when_no_resumable_conversation(client: AsyncClient) -> None:
    user_id = uuid4()
    task_id = uuid4()
    task_form_id = uuid4()
    reply = ConversationReply(
        conversation_id=uuid4(), substate=ActiveSubstate.AWAITING_INPUT, text="คำถามแรก"
    )
    _override_liff_user(user_id)

    with (
        patch(
            "src.chat.liff.service.find_resumable_conversation",
            AsyncMock(return_value=None),
        ),
        patch("src.chat.liff.load_chat_form", AsyncMock(return_value=MagicMock())),
        patch("src.chat.liff.parent_picker.kind_for_handler", return_value=None),
        patch("src.chat.liff.fetch_last_answer", AsyncMock(return_value=None)),
        patch(
            "src.chat.liff.service.start_conversation", AsyncMock(return_value=reply)
        ) as start_mock,
        patch("src.chat.liff.push_text", AsyncMock()) as push_text_mock,
    ):
        resp = await client.post(
            f"/line/liff/tasks/{task_id}/start",
            json={"task_form_id": str(task_form_id), "handler": "farm_activity"},
        )

    assert resp.status_code == 200
    start_mock.assert_awaited_once()
    push_text_mock.assert_awaited_once_with("Uabc", "คำถามแรก")


async def test_start_task_offers_autofill_instead_of_starting_blind(client: AsyncClient) -> None:
    user_id = uuid4()
    task_id = uuid4()
    task_form_id = uuid4()
    _override_liff_user(user_id)

    with (
        patch(
            "src.chat.liff.service.find_resumable_conversation",
            AsyncMock(return_value=None),
        ),
        patch("src.chat.liff.load_chat_form", AsyncMock(return_value=MagicMock(sections=[]))),
        patch("src.chat.liff.parent_picker.kind_for_handler", return_value=None),
        patch("src.chat.liff.fetch_last_answer", AsyncMock(return_value={"note": "old"})),
        patch("src.chat.liff.reuse.sanitize_for_autofill", AsyncMock(return_value={})),
        patch("src.chat.liff.reuse.format_autofill_preview", return_value=""),
        patch("src.chat.liff.service.start_conversation", AsyncMock()) as start_mock,
        patch("src.chat.liff.push_autofill_offer", AsyncMock()) as offer_mock,
    ):
        resp = await client.post(
            f"/line/liff/tasks/{task_id}/start",
            json={"task_form_id": str(task_form_id), "handler": "farm_activity"},
        )

    assert resp.status_code == 200
    offer_mock.assert_awaited_once()
    start_mock.assert_not_called()


async def test_start_task_tells_farmer_when_parent_choices_are_empty(client: AsyncClient) -> None:
    user_id = uuid4()
    task_id = uuid4()
    task_form_id = uuid4()
    _override_liff_user(user_id)

    with (
        patch(
            "src.chat.liff.service.find_resumable_conversation",
            AsyncMock(return_value=None),
        ),
        patch("src.chat.liff.load_chat_form", AsyncMock(return_value=MagicMock())),
        patch(
            "src.chat.liff.parent_picker.kind_for_handler",
            AsyncMock(return_value="farm_activity"),
        ),
        patch("src.chat.liff.parent_picker.choices_for", AsyncMock(return_value=[])),
        patch("src.chat.liff.parent_picker.EMPTY_PROMPT", {"farm_activity": "ยังไม่มีแปลง"}),
        patch("src.chat.liff.service.start_conversation", AsyncMock()) as start_mock,
        patch("src.chat.liff.push_text", AsyncMock()) as push_text_mock,
    ):
        resp = await client.post(
            f"/line/liff/tasks/{task_id}/start",
            json={"task_form_id": str(task_form_id), "handler": "farm_activity"},
        )

    assert resp.status_code == 200
    push_text_mock.assert_awaited_once_with("Uabc", "ยังไม่มีแปลง")
    start_mock.assert_not_called()


async def test_start_task_treats_fetch_last_answer_failure_as_no_offer(client: AsyncClient) -> None:
    # Same "never block a plain start over a Go hiccup" reasoning as
    # router.py's "start" postback branch.
    user_id = uuid4()
    task_id = uuid4()
    task_form_id = uuid4()
    reply = ConversationReply(
        conversation_id=uuid4(), substate=ActiveSubstate.AWAITING_INPUT, text="คำถามแรก"
    )
    _override_liff_user(user_id)

    with (
        patch(
            "src.chat.liff.service.find_resumable_conversation",
            AsyncMock(return_value=None),
        ),
        patch("src.chat.liff.load_chat_form", AsyncMock(return_value=MagicMock())),
        patch("src.chat.liff.parent_picker.kind_for_handler", return_value=None),
        patch(
            "src.chat.liff.fetch_last_answer",
            AsyncMock(side_effect=UpstreamServiceError("Go is down")),
        ),
        patch(
            "src.chat.liff.service.start_conversation", AsyncMock(return_value=reply)
        ) as start_mock,
        patch("src.chat.liff.push_autofill_offer", AsyncMock()) as offer_mock,
        patch("src.chat.liff.push_text", AsyncMock()),
    ):
        resp = await client.post(
            f"/line/liff/tasks/{task_id}/start",
            json={"task_form_id": str(task_form_id), "handler": "farm_activity"},
        )

    assert resp.status_code == 200
    start_mock.assert_awaited_once()
    offer_mock.assert_not_called()


# --- _push dispatch --------------------------------------------------------


async def test_push_dispatches_confirm_prompt_for_awaiting_confirmation() -> None:
    reply = ConversationReply(
        conversation_id=uuid4(),
        substate=ActiveSubstate.AWAITING_CONFIRMATION,
        text="ยืนยันไหม?",
    )
    with patch("src.chat.liff.push_confirm_prompt", AsyncMock()) as mock:
        await liff_tasks._push("Uabc", reply)

    mock.assert_awaited_once_with("Uabc", "ยืนยันไหม?", reply.conversation_id)


async def test_push_dispatches_quick_reply_choices() -> None:
    reply = ConversationReply(
        conversation_id=uuid4(),
        substate=ActiveSubstate.AWAITING_INPUT,
        text="เลือกคำตอบ",
        choices=[Choice(id="1", label="ใช่"), Choice(id="2", label="ไม่")],
    )
    with patch("src.chat.liff.push_text", AsyncMock()) as mock:
        await liff_tasks._push("Uabc", reply)

    args, kwargs = mock.await_args
    assert args[:2] == ("Uabc", "เลือกคำตอบ")
    quick_reply = kwargs["quick_reply"] if "quick_reply" in kwargs else args[2]
    assert [opt.label for opt in quick_reply] == ["ใช่", "ไม่"]


async def test_push_dispatches_plain_text() -> None:
    reply = ConversationReply(
        conversation_id=uuid4(), substate=ActiveSubstate.AWAITING_INPUT, text="พิมพ์คำตอบ"
    )
    with patch("src.chat.liff.push_text", AsyncMock()) as mock:
        await liff_tasks._push("Uabc", reply)

    mock.assert_awaited_once_with("Uabc", "พิมพ์คำตอบ")


async def test_start_task_uses_the_tasks_own_form_not_the_one_in_the_body(
    client: AsyncClient, task_form: TaskForm
) -> None:
    """A hand-made request naming another form (or handler) can't make the
    bot walk through a form the caller was never given."""
    _override_liff_user(uuid4())
    reply = ConversationReply(
        conversation_id=uuid4(), substate=ActiveSubstate.AWAITING_INPUT, text="คำถามแรก"
    )

    with (
        patch(
            "src.chat.liff.service.find_resumable_conversation",
            AsyncMock(return_value=None),
        ),
        patch("src.chat.liff.load_chat_form", AsyncMock(return_value=MagicMock())) as load_mock,
        patch("src.chat.liff.parent_picker.kind_for_handler", return_value=None) as kind_mock,
        patch("src.chat.liff.fetch_last_answer", AsyncMock(return_value=None)) as last_mock,
        patch(
            "src.chat.liff.service.start_conversation", AsyncMock(return_value=reply)
        ) as start_mock,
        patch("src.chat.liff.push_text", AsyncMock()),
    ):
        resp = await client.post(
            f"/line/liff/tasks/{uuid4()}/start",
            json={"task_form_id": str(uuid4()), "handler": "someone_elses_handler"},
        )

    assert resp.status_code == 200
    load_mock.assert_awaited_once_with(None, str(task_form.form_id))
    kind_mock.assert_called_once_with(None, "farm_activity")
    assert last_mock.await_args.kwargs["handler"] == "farm_activity"
    assert start_mock.await_args.kwargs["task_form_id"] == task_form.form_id


async def test_start_task_works_without_form_fields_in_the_body(client: AsyncClient) -> None:
    _override_liff_user(uuid4())
    reply = ConversationReply(
        conversation_id=uuid4(), substate=ActiveSubstate.AWAITING_INPUT, text="คำถามแรก"
    )

    with (
        patch(
            "src.chat.liff.service.find_resumable_conversation",
            AsyncMock(return_value=None),
        ),
        patch("src.chat.liff.load_chat_form", AsyncMock(return_value=MagicMock())),
        patch("src.chat.liff.parent_picker.kind_for_handler", return_value=None),
        patch("src.chat.liff.fetch_last_answer", AsyncMock(return_value=None)),
        patch(
            "src.chat.liff.service.start_conversation", AsyncMock(return_value=reply)
        ) as start_mock,
        patch("src.chat.liff.push_text", AsyncMock()),
    ):
        resp = await client.post(f"/line/liff/tasks/{uuid4()}/start", json={})

    assert resp.status_code == 200
    start_mock.assert_awaited_once()


async def test_start_task_on_a_task_not_for_the_caller_is_not_found(client: AsyncClient) -> None:
    _override_liff_user(uuid4())

    with (
        patch("src.chat.liff._visible_task_form", AsyncMock(return_value=None)),
        patch("src.chat.liff.service.find_resumable_conversation", AsyncMock()) as find_mock,
        patch("src.chat.liff.service.start_conversation", AsyncMock()) as start_mock,
        patch("src.chat.liff.push_text", AsyncMock()) as push_mock,
    ):
        resp = await client.post(
            f"/line/liff/tasks/{uuid4()}/start",
            json={"task_form_id": str(uuid4()), "handler": "farm_activity"},
        )

    assert resp.status_code == 404
    find_mock.assert_not_called()
    start_mock.assert_not_called()
    push_mock.assert_not_called()
