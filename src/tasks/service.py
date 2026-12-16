"""Reading tasks: the task list, one task's answer, its form, all its answers.

One function per action, shared by every door: the mobile app's
/api/v1/tasks routes now, LINE and LIFF once the chatbot calls these instead
of Go over HTTP (docs-and-plan#259). Ported from mobile-backend's
form_handler.go (GetTasks, GetTaskResponse, GetTaskForm, GetTaskResponses);
same rows, same order, same statuses.

Permissions are the keys the farmer role already has, so nothing new needs
granting: reading a task or its form needs read:form:assigned (or
read:form:all, which researchers have), and reading answers needs
read:response:own. Go checked only for a valid login here; every role that
can actually fill a form has these.
"""

from datetime import date, datetime
from typing import Any
from uuid import UUID

from src import clock, db
from src.actor import Actor, require
from src.database import Session
from src.db.forms import TaskForm
from src.db.tasks import TaskRow
from src.exceptions import Forbidden, NotFound
from src.forms.detail import load_form
from src.forms.schemas import FormOut
from src.line import plot_picker
from src.tasks.schemas import ResponseOut, TaskFormOut, TaskOut

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 500


def _caller(actor: Actor) -> UUID:
    """These are all "my ..." reads, so there has to be a person."""
    if actor.user_id is None:
        raise Forbidden("A user is required")
    return actor.user_id


def _require_form_reader(actor: Actor) -> None:
    if not actor.can("read:form:all"):
        require(actor, "read:form:assigned")


def status_of(task: TaskRow, form: TaskForm | None, bangkok_now: datetime) -> str:
    """The task's status for one user.

    A single-submit task is COMPLETED once answered, otherwise OVERDUE after
    close_at. A multi-submit task is never COMPLETED (the farmer files
    several rows against it), so it is IN_PROGRESS once answered until
    close_at, then OVERDUE. close_at is Bangkok wall-clock, so `bangkok_now`
    is naive Bangkok time (docs-and-plan#254).
    """
    overdue = task.close_at is not None and bangkok_now > task.close_at
    if form is not None and form.is_multiple_submit:
        if overdue:
            return "OVERDUE"
        return "IN_PROGRESS" if task.answered else "NOT_STARTED"
    if task.answered:
        return "COMPLETED"
    return "OVERDUE" if overdue else "NOT_STARTED"


async def list_for(
    session: Session,
    actor: Actor,
    *,
    open_on: date | None = None,
    page: int = 0,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> list[TaskOut]:
    """The caller's tasks, newest first, each with its status for the caller.

    Out-of-range paging falls back the way Go did instead of failing: a
    negative page means the first, a size outside 1..500 means 50 or 500.
    """
    _require_form_reader(actor)
    user_id = _caller(actor)
    page = max(page, 0)
    if page_size <= 0:
        page_size = DEFAULT_PAGE_SIZE
    page_size = min(page_size, MAX_PAGE_SIZE)

    tasks = await db.tasks.tasks_for_user(
        session, user_id, open_on=open_on, limit=page_size, offset=page * page_size
    )
    forms = await db.forms.forms_of_tasks(session, [task.task_id for task in tasks])
    now = clock.bangkok_now().replace(tzinfo=None)
    out = []
    for task in tasks:
        form = forms.get(task.task_id)
        out.append(
            TaskOut(
                task_id=task.task_id,
                title=task.title,
                description=task.description,
                open_at=task.open_at,
                close_at=task.close_at,
                task_form_id=form.form_id if form else None,
                handler=form.handler if form else None,
                is_multiple_submit=form.is_multiple_submit if form else False,
                status=status_of(task, form, now),
            )
        )
    return out


async def get(session: Session, actor: Actor, task_id: UUID) -> dict[str, Any]:
    """The caller's most recent answer to this task, as a bare answer object
    (the shape the mobile app parses)."""
    require(actor, "read:response:own")
    answer = await db.tasks.latest_answer(session, _caller(actor), task_id)
    if answer is None:
        raise NotFound("No answer to this task yet")
    return answer


async def get_form(session: Session, actor: Actor, task_id: UUID) -> TaskFormOut:
    """The form to fill for this task, plus its version for the app's cache.

    A task assigned only to other people is not found, the same as in the
    task list (Go and Kotlin served any task's form to any farmer). Readers
    with read:form:all (researchers) see every form.
    """
    _require_form_reader(actor)
    if not actor.can("read:form:all") and not await db.tasks.task_visible_to(
        session, _caller(actor), task_id
    ):
        raise NotFound("No form for this task")
    task_form = await db.forms.form_of_task(session, task_id)
    if task_form is None:
        raise NotFound("No form for this task")
    # The one filling it in sees only their own stations, hubs, batches and
    # harvests; a researcher reading any form sees every choice.
    owner = None if actor.can("read:form:all") else _caller(actor)
    form = await load_form(session, task_form.form_id, owner)
    if form is None:
        raise NotFound("No form for this task")
    if not actor.can("read:form:all"):
        form = await _scope_to_farmer(session, _caller(actor), form)
    return TaskFormOut(form=form, version=task_form.version)


async def _scope_to_farmer(session: Session, user_id: UUID, form: FormOut) -> FormOut:
    """`form` with its farm and plot questions offering only this farmer's
    own farms and plots (docs-and-plan#392).

    load_form fills those choices from the global ref lists -- every farm and
    plot in the system -- so the app showed farmers each other's farms. LINE
    already narrowed them (US2-13); this applies the same rule, through the
    same plot_picker.farmer_owned_ids, to the app's task form, so the two
    can't disagree. Researchers (read:form:all) keep the full lists.
    """
    sections = []
    changed = False
    for section in form.sections:
        questions = []
        for question in section.questions:
            if question.choices and question.field_name:
                owned = await plot_picker.farmer_owned_ids(session, user_id, question.field_name)
                if owned is not None:
                    kept = [choice for choice in question.choices if choice.id in owned]
                    if len(kept) != len(question.choices):
                        question = question.model_copy(update={"choices": kept})
                        changed = True
            questions.append(question)
        sections.append(section.model_copy(update={"questions": questions}))
    if not changed:
        return form
    return form.model_copy(update={"sections": sections})


async def my_responses(session: Session, actor: Actor, task_id: UUID) -> list[ResponseOut]:
    """Every answer the caller filed against this task, newest first. Empty,
    not an error, when there are none."""
    require(actor, "read:response:own")
    rows = await db.tasks.responses_of_user(session, _caller(actor), task_id)
    return [ResponseOut.model_validate(row, from_attributes=True) for row in rows]
