"""chat.liff._visible_task_form against real Postgres: LIFF start_task only
opens the task's own form, and only for a task the caller may see
(docs-and-plan#354)."""

from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from src.chat.liff import _visible_task_form
from tests.db.conftest import insert


async def _user(session: AsyncSession) -> UUID:
    user_id = await insert(session, "auth.user_account", username=f"liff-{uuid4()}")
    assert isinstance(user_id, UUID)
    return user_id


async def _task(
    session: AsyncSession, *, handler: str | None = "farm_activity"
) -> tuple[UUID, UUID]:
    task_id = await insert(session, "form.task", title="T")
    form_id = await insert(session, "form.task_form", task_id=task_id, title="F", handler=handler)
    assert isinstance(task_id, UUID) and isinstance(form_id, UUID)
    return task_id, form_id


async def test_a_task_for_everyone_gives_its_own_form(db_session: AsyncSession) -> None:
    task_id, form_id = await _task(db_session)

    found = await _visible_task_form(db_session, await _user(db_session), task_id)

    assert found is not None
    assert (found.form_id, found.handler) == (form_id, "farm_activity")


async def test_a_task_assigned_only_to_someone_else_gives_nothing(db_session: AsyncSession) -> None:
    task_id, _ = await _task(db_session)
    await insert(db_session, "form.assignment", task_id=task_id, user_id=await _user(db_session))

    assert await _visible_task_form(db_session, await _user(db_session), task_id) is None


async def test_a_task_assigned_to_me_gives_its_form(db_session: AsyncSession) -> None:
    task_id, form_id = await _task(db_session)
    me = await _user(db_session)
    await insert(db_session, "form.assignment", task_id=task_id, user_id=me)

    found = await _visible_task_form(db_session, me, task_id)

    assert found is not None and found.form_id == form_id


async def test_a_form_with_no_handler_or_no_task_gives_nothing(db_session: AsyncSession) -> None:
    task_id, _ = await _task(db_session, handler=None)
    me = await _user(db_session)

    assert await _visible_task_form(db_session, me, task_id) is None
    assert await _visible_task_form(db_session, me, uuid4()) is None
