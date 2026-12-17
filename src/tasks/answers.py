"""Submitting and editing an answer to a task.

Ported from mobile-backend's submitAnswerForUser (POST /tasks and the
chatbot's POST /service/tasks) and UpdateTaskResponse (PUT /tasks). One
function per action for every door: the mobile app's routes now, the
chatbot once it calls these in-process instead of Go (docs-and-plan#259).

Order, as in Go: find the task's form, refuse a form type that can't be
saved yet, validate the whole answer (nothing is written until it passes),
then save the response and write its handler-table row in one transaction.
Only the form's own checked fields reach the handler table (dissect's
allow-list), so a hand-made request can't set a column the form never asks.

A farmer may only file, or edit, an answer about one of their own farms
(farmer_farm). Anyone may only pick their own station, hub, batch or harvest:
those choices are loaded for the caller (forms.detail.load_form).
Hub collectors and processors record work on other people's farms, so their
farm choice is not limited. Go checked neither.

Permissions (database V35): create:response:own to submit, update:response:own
to edit one of your own answers. Go accepted any signed-in user.
"""

from typing import Any
from uuid import UUID, uuid4

from src import clock, db
from src.actor import Actor, require
from src.database import Session, savepoint, transaction
from src.exceptions import (
    AnswerRejectedByDatabase,
    Forbidden,
    Invalid,
    NotFound,
    TaskNotOpenYet,
)
from src.forms.detail import load_form
from src.forms.schemas import FormOut
from src.forms.validation import answer_errors, checked_fields
from src.system_log import events
from src.tasks import dissect, photos
from src.tasks.schemas import AnswerSavedOut

SUBMITTED = "ส่งงานเรียบร้อยแล้ว"
EDITED = "แก้ไขข้อมูลเรียบร้อยแล้ว"
_NO_FORM = "ไม่พบแบบฟอร์มสำหรับงานที่ระบุ"
_NO_RESPONSE = "ไม่พบข้อมูลที่ต้องการแก้ไข"
_NOT_MY_FARM = "ฟาร์มนี้ไม่ได้อยู่ในรายชื่อฟาร์มของคุณ"
# Roles that record work on other people's farms.
_ANY_FARM_ROLES = frozenset({"hub_collector", "processor"})


def _caller(actor: Actor) -> UUID:
    if actor.user_id is None:
        raise Forbidden("A user is required")
    return actor.user_id


async def _form_for(session: Session, user_id: UUID, task_id: UUID) -> tuple[UUID, str, FormOut]:
    """(form_id, handler, form) of a task the caller may see; NotFound
    otherwise, the same rule as the task list and the task form. The form's
    station/hub/batch/harvest choices are the caller's own, so the answer
    check refuses someone else's."""
    task_form = None
    if await db.tasks.task_visible_to(session, user_id, task_id):
        task_form = await db.forms.form_of_task(session, task_id)
    form = await load_form(session, task_form.form_id, user_id) if task_form else None
    if task_form is None or form is None or task_form.handler is None:
        raise NotFound(_NO_FORM)
    return task_form.form_id, task_form.handler, form


def _farm_owner(actor: Actor, user_id: UUID) -> UUID | None:
    """Whose farms the answer's farm_id must be one of: the caller's when
    they are a farmer and not also a hub collector or processor, else None."""
    if "farmer" in actor.roles and not actor.roles & _ANY_FARM_ROLES:
        return user_id
    return None


async def _farm_errors(
    session: Session, farmer_id: UUID | None, answer: dict[str, Any]
) -> dict[str, str]:
    value = answer.get("farm_id")
    if farmer_id is None or not isinstance(value, str) or not value.strip():
        return {}
    try:
        farm_id = UUID(value.strip())
    except ValueError:
        return {}  # not a farm id at all: the type checks report it
    if farm_id in await db.agriculture.farm_ids_of_farmer(session, farmer_id):
        return {}
    return {"farm_id": _NOT_MY_FARM}


async def _check(
    session: Session,
    form: FormOut,
    answer: dict[str, Any],
    farmer_id: UUID | None = None,
    *,
    user_id: UUID,
    task_id: UUID,
) -> None:
    """Every field problem at once: the form's own checks, whether each
    dependent choice belongs to its parent (a plot of the chosen farm), for
    a farmer (`farmer_id`) whether the chosen farm is one of theirs, and
    whether each photo is one this person uploaded for this task."""
    errors = answer_errors(form, answer)
    for field, message in (await dissect.dependency_errors(session, answer)).items():
        errors.setdefault(field, message)
    for field, message in (await _farm_errors(session, farmer_id, answer)).items():
        errors.setdefault(field, message)
    photo_problems = await photos.photo_errors(session, form, answer, user_id, task_id)
    for field, message in photo_problems.items():
        errors.setdefault(field, message)
    if errors:
        raise Invalid("ข้อมูลไม่ผ่านการตรวจสอบ", fields=errors)


def _labelled(error: AnswerRejectedByDatabase, form: FormOut) -> Invalid:
    """Name the field the way the farmer saw it: "'น้ำหนัก (กก.)' ..."."""
    labels = {
        q.field_name: q.label
        for section in form.sections
        for q in section.questions
        if q.field_name and q.label
    }
    message = AnswerRejectedByDatabase.MESSAGES[error.reason]
    label = labels.get(error.column or "")
    if label:
        message = f"'{label}' {message}"
    return Invalid("ข้อมูลไม่ผ่านการตรวจสอบ", fields={error.column or "answer": message})


async def _open_yet(session: Session, task_id: UUID) -> None:
    """Refuse an answer before the task opens. open_at is Bangkok wall-clock,
    so it is compared with naive Bangkok now (docs-and-plan#254). A late
    answer (after close_at) is still taken: the task shows OVERDUE."""
    window = await db.tasks.task_window(session, task_id)
    opens = window.open_at if window else None
    if opens is not None and clock.bangkok_now().replace(tzinfo=None) < opens:
        raise TaskNotOpenYet(f"งานนี้ยังไม่เปิดให้ส่ง จะเปิดวันที่ {opens:%d/%m/%Y} เวลา {opens:%H:%M} น.")


async def submit(
    session: Session,
    actor: Actor,
    task_id: UUID,
    answer: dict[str, Any],
    *,
    commit: bool = True,
) -> AnswerSavedOut:
    """Save the caller's answer to a task and write it into its handler table.

    A multi-submit task takes as many answers as the farmer files; a
    single-submit one takes a new answer each time too, as in Go (the app
    edits instead once it sees COMPLETED). Not before the task opens
    (TaskNotOpenYet, 409).

    commit=False saves inside the caller's transaction and leaves committing
    to the caller: the chat confirm holds a row lock that a commit here would
    release (docs-and-plan#368).
    """
    require(actor, "create:response:own")
    user_id = _caller(actor)
    form_id, handler, form = await _form_for(session, user_id, task_id)
    await _open_yet(session, task_id)
    await dissect.handler_table(session, handler)  # 501 before anything is written
    await _check(
        session, form, answer, _farm_owner(actor, user_id), user_id=user_id, task_id=task_id
    )
    # Go stored the task id inside the answer too; readers of old rows rely on it.
    stored = {**answer, "task_id": str(task_id)}
    response_id = uuid4()
    try:
        async with transaction(session) if commit else savepoint(session):
            await db.tasks.insert_response(
                session,
                response_id=response_id,
                task_id=task_id,
                task_form_id=form_id,
                user_id=user_id,
                answer=stored,
                submitted_at=clock.utc_now_naive(),
                status="COMPLETED",
            )
            row = await dissect.dissect(session, handler, stored, checked_fields(form))
            if row:
                await db.tasks.record_response_row(session, response_id, handler, row)
    except AnswerRejectedByDatabase as error:
        raise _labelled(error, form) from error
    _completed(actor, user_id, form_id, "submit")
    return AnswerSavedOut(message=SUBMITTED, response_id=response_id)


async def edit(
    session: Session,
    actor: Actor,
    task_id: UUID,
    answer: dict[str, Any],
    response_id: UUID | None = None,
) -> AnswerSavedOut:
    """Rewrite one of the caller's answers to a task: `response_id`, or the
    most recent one when None (Go's PUT /tasks without an id).

    The row the answer wrote into the handler table at submit time is
    updated too, in the same transaction: every column that is one of the
    form's questions takes the new answer's value (None where the new answer
    leaves it out). An answer from before docs-and-plan#381 has no
    recorded row, so only its saved answer changes, as in Go.
    """
    require(actor, "update:response:own")
    user_id = _caller(actor)
    form_id, _, form = await _form_for(session, user_id, task_id)
    # Same farm rule as submit, so an edit can't move an answer onto a farm
    # the caller could not have submitted it about.
    await _check(
        session, form, answer, _farm_owner(actor, user_id), user_id=user_id, task_id=task_id
    )
    target = response_id or await db.tasks.latest_response_id(session, user_id, task_id)
    if target is None:
        raise NotFound(_NO_RESPONSE)
    stored = {**answer, "task_id": str(task_id)}
    try:
        async with transaction(session):
            updated = await db.tasks.update_response(
                session,
                response_id=target,
                task_id=task_id,
                user_id=user_id,
                answer=stored,
                submitted_at=clock.utc_now_naive(),
            )
            if not updated:
                raise NotFound(_NO_RESPONSE)
            row = await db.tasks.response_row(session, target)
            if row is not None:
                fields = checked_fields(form)
                values = {field: stored.get(field) for field in fields}
                await dissect.rewrite(session, row.handler, row.row_pk, values, fields)
    except AnswerRejectedByDatabase as error:
        raise _labelled(error, form) from error
    _completed(actor, user_id, form_id, "edit")
    return AnswerSavedOut(message=EDITED, response_id=target)


def _completed(actor: Actor, user_id: UUID, form_id: UUID, mode: str) -> None:
    """End of the fill_form attempt the app (X-Flow-Id) or the chat
    (events.flow_scope) is in. App, web and LINE all save through here."""
    events.complete_flow(
        "fill_form",
        user_id=user_id,
        roles=actor.roles,
        form_id=form_id,
        channel="line" if actor.channel in ("line", "liff") else None,
        props={"mode": mode},
    )
