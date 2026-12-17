"""A researcher's view of a form's answers (FORM-12, FORM-13, FORM-14), ported
from web-backend's FormResponseController and ResponseReviewController:

- answers_by_question  GET /forms/{id}/responses: one row per question, every
                       person's answer to it (paged by response), hub
                       collectors' too
- review               GET /forms/{id}/responses?view=review: one row per
                       submission, field by field, newest first, with where
                       the chatbot got each value
- one_response         GET /forms/{id}/responses/{rid}
- correct              PATCH .../responses/{rid}/fields/{field}: fix one field;
                       the answer and its audit row are written together

`{id}` is a form id (docs-and-plan#271); answers are found through its task.
A correction also updates the handler-table row the submission wrote, when
the submission recorded which row that was (answers from before
docs-and-plan#381 did not).
"""

from typing import Any
from uuid import UUID

from src import clock, db
from src.actor import Actor, require
from src.database import Session, transaction
from src.db.forms import FormQuestion, TaskForm
from src.db.tasks import TaskResponse
from src.exceptions import (
    AnswerRejectedByDatabase,
    Forbidden,
    FormNotFound,
    Invalid,
    ResponseNotFound,
)
from src.forms import coercion, detail
from src.forms.schemas import (
    AnswerOut,
    CorrectionIn,
    QuestionAnswersOut,
    ResponseOut,
    ReviewFieldOut,
    SubmissionOut,
)
from src.system_log import events
from src.tasks import dissect, photos

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 500


def _page(page: int, size: int) -> tuple[int, int]:
    errors = {}
    if page < 0:
        errors["page"] = "page must be 0 or more"
    if not 1 <= size <= MAX_PAGE_SIZE:
        errors["size"] = f"size must be between 1 and {MAX_PAGE_SIZE}"
    if errors:
        raise Invalid(fields=errors)
    return size, page * size


async def _form(session: Session, form_id: UUID) -> TaskForm:
    form = await db.forms.form_by_id(session, form_id)
    if form is None:
        raise FormNotFound()
    return form


async def _names(session: Session, user_ids: list[UUID]) -> dict[UUID, str]:
    """Who sent each answer, for both views: their farmer name, else their
    processor name, else their hub collector name, else their username.
    Kotlin's per-question view dropped anyone without a farmer or processor
    profile; since hub collectors submit answers too (#17), it keeps everyone."""
    names = await db.auth.usernames(session, user_ids)
    names |= await db.processing.hub_collector_names(session, user_ids)
    names |= await db.processing.processor_names(session, user_ids)
    names |= await db.agriculture.farmer_names(session, user_ids)  # a farmer's name first
    return names


# ---- the names behind choice answers (docs-and-plan#346) ----------------------------

Labels = dict[tuple[str, str], str]


def _is_choice(input_type: str | None) -> bool:
    return (input_type or "").upper() == "OPTION"


def _ids(stored: Any) -> list[str]:
    """The choice ids in one stored answer: one, or several for a multi-choice."""
    if isinstance(stored, list):
        return [str(v) for v in stored if v is not None and not isinstance(v, dict | list)]
    if stored is None or isinstance(stored, dict):
        return []
    return [str(stored)]


async def _labels(
    session: Session, questions: list[FormQuestion], responses: list[TaskResponse]
) -> Labels:
    """(field, stored id) -> its choice's name, for every choice answer on the
    page. Each distinct id is looked up once, not once per row."""
    fields = {q.field_name for q in questions if q.field_name and _is_choice(q.input_type)}
    wanted = {
        (field, choice_id)
        for r in responses
        if isinstance(r.answer, dict)
        for field in fields
        for choice_id in _ids(r.answer.get(field))
    }
    found: Labels = {}
    for field, choice_id in sorted(wanted):
        name = await detail.ref_label(session, field, choice_id)
        if name is not None and name != choice_id:
            found[(field, choice_id)] = name
    return found


def _label_of(labels: Labels, field: str | None, stored: Any) -> str | None:
    """The name(s) for one stored answer, comma-joined for a multi-choice; None
    unless every id in it has a name."""
    ids = _ids(stored)
    if field is None or not ids:
        return None
    names = [labels.get((field, i)) for i in ids]
    if any(n is None for n in names):
        return None
    return ", ".join(n for n in names if n is not None)


# ---- one row per question -----------------------------------------------------------


async def answers_by_question(
    session: Session, actor: Actor, form_id: UUID, *, page: int = 0, size: int = DEFAULT_PAGE_SIZE
) -> list[QuestionAnswersOut]:
    require(actor, "read:response:all")
    form = await _form(session, form_id)
    limit, offset = _page(page, size)
    responses = await db.tasks.responses_of_task(session, form.task_id, limit=limit, offset=offset)
    if not responses:
        return []
    names = await _names(session, list({r.user_id for r in responses}))
    # One row per field, in question order; a field asked twice keeps its
    # first place and its last label, as Kotlin's map did.
    labels: dict[str | None, str] = {}
    questions = await db.forms.form_questions(session, form_id)
    for q in questions:
        labels[q.field_name] = q.label or q.field_name or ""
    choices = await _labels(session, questions, responses)
    photo_links = await _photo_links(session, questions, responses)
    return [
        QuestionAnswersOut(
            question_title=label,
            answers=[
                AnswerOut(
                    full_name=names.get(r.user_id, ""),
                    answer=coercion.as_text(r.answer[field]),
                    answer_label=_label_of(choices, field, r.answer[field]),
                    image_url=_link_of(photo_links, r.answer[field]),
                )
                for r in responses
                if field is not None
                and isinstance(r.answer, dict)
                and r.answer.get(field) is not None
            ],
        )
        for field, label in labels.items()
    ]


# ---- the review table ---------------------------------------------------------------


def _review_questions(questions: list[FormQuestion]) -> list[FormQuestion]:
    """Each asked field once, in question order, label and type defaulted."""
    seen: dict[str, FormQuestion] = {}
    for q in questions:
        if q.field_name and q.field_name not in seen:
            seen[q.field_name] = FormQuestion(
                q.question_id, q.field_name, q.label or q.field_name, q.input_type or "VARCHAR"
            )
    return list(seen.values())


async def _sources(
    session: Session, task_id: UUID, responses: list[TaskResponse], questions: list[FormQuestion]
) -> dict[UUID, dict[str, str]]:
    """response_id -> field_name -> how the chatbot got it. There's no key from
    an answer to the conversation that sent it, so: the person's finished
    conversation about this task that last changed closest to when the
    answer was sent. An answer from the mobile app has none."""
    conversations = await db.chat.completed_conversations(
        session, list({r.user_id for r in responses}), task_id
    )
    picked: dict[UUID, UUID] = {}
    for r in responses:
        mine = [c for c in conversations if c.user_id == r.user_id and c.updated_at is not None]
        if not mine or r.submitted_at is None:
            continue
        sent = r.submitted_at
        closest = min(mine, key=lambda c: abs(((c.updated_at or sent) - sent).total_seconds()))
        picked[r.response_id] = closest.conversation_id
    by_conversation = await db.chat.answer_sources(session, list(set(picked.values())))
    field_of = {q.question_id: q.field_name for q in questions if q.field_name}
    return {
        response_id: {
            field_of[question_id]: source
            for question_id, source in by_conversation.get(conversation_id, {}).items()
            if question_id in field_of
        }
        for response_id, conversation_id in picked.items()
    }


async def _photo_links(
    session: Session, questions: list[FormQuestion], responses: list[TaskResponse]
) -> dict[str, str]:
    """Stored value -> signed link, for every photo answer in `responses`."""
    fields = {q.field_name for q in questions if (q.input_type or "").upper() == photos.IMAGE}
    values = [
        r.answer[field]
        for r in responses
        if isinstance(r.answer, dict)
        for field in fields
        if field and r.answer.get(field) is not None
    ]
    return await photos.links(session, values)


def _link_of(links: dict[str, str], stored: Any) -> str | None:
    return links.get(stored) if isinstance(stored, str) else None


def _field(
    question: FormQuestion,
    stored: Any,
    source: str | None,
    labels: Labels,
    links: dict[str, str] | None = None,
) -> ReviewFieldOut:
    return ReviewFieldOut(
        field_name=question.field_name or "",
        label=question.label or "",
        input_type=question.input_type or "VARCHAR",
        value=coercion.display(stored),
        source=source,
        # A multi-choice answer (a list) can't be corrected yet: one pick only.
        editable=coercion.is_editable(question.input_type) and not isinstance(stored, list),
        value_label=_label_of(labels, question.field_name, stored),
        image_url=_link_of(links or {}, stored),
    )


async def review(
    session: Session,
    actor: Actor,
    form_id: UUID,
    *,
    ai_only: bool = False,
    page: int = 0,
    size: int = DEFAULT_PAGE_SIZE,
) -> list[SubmissionOut]:
    """Every submission, newest first, each question of the form in order,
    including the ones left empty (where an AI is likeliest to have missed
    something). `ai_only` keeps the people with at least one AI-extracted
    answer for this task."""
    require(actor, "read:response:all")
    form = await _form(session, form_id)
    limit, offset = _page(page, size)
    only = await db.chat.users_with_ai_answers(session, form.task_id) if ai_only else None
    responses = await db.tasks.responses_of_task(
        session, form.task_id, limit=limit, offset=offset, newest_first=True, only_users=only
    )
    if not responses:
        return []
    all_questions = await db.forms.form_questions(session, form_id)
    questions = _review_questions(all_questions)
    sources = await _sources(session, form.task_id, responses, all_questions)
    names = await _names(session, list({r.user_id for r in responses}))
    choices = await _labels(session, questions, responses)
    photo_links = await _photo_links(session, questions, responses)
    return [
        SubmissionOut(
            response_id=r.response_id,
            submitter=names.get(r.user_id, ""),
            submitted_at=r.submitted_at,
            fields=[
                _field(
                    q,
                    r.answer.get(q.field_name) if isinstance(r.answer, dict) else None,
                    sources.get(r.response_id, {}).get(q.field_name or ""),
                    choices,
                    photo_links,
                )
                for q in questions
            ],
        )
        for r in responses
    ]


# ---- one answer ---------------------------------------------------------------------


async def one_response(
    session: Session, actor: Actor, form_id: UUID, response_id: UUID
) -> ResponseOut:
    """Kotlin answered 404 for every one (it matched the form id against the
    task id, docs-and-plan#270); this finds the answer through the task."""
    require(actor, "read:response:all")
    form = await _form(session, form_id)
    found = await db.tasks.response_of_task(session, form.task_id, response_id)
    if found is None:
        raise ResponseNotFound()
    return ResponseOut(
        response_id=found.response_id,
        form_id=form_id,
        user_id=found.user_id,
        submitted_at=found.submitted_at,
        answer=found.answer,
        status=found.status,
    )


# ---- a correction -------------------------------------------------------------------


def _refuse(message: str) -> Invalid:
    return Invalid(message, fields={"value": message})


async def _choice_correction(
    session: Session, field_name: str, raw: str, answer: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """The new id for a choice field, and the dependent answers it orphans
    (field -> old value), which the caller clears (docs-and-plan#347).

    The id must be one of the field's choices. A dependent field's pick (a
    plot) must belong to the parent already answered (the farm). Changing a
    parent clears a dependent answer that no longer belongs to it, rather
    than refusing: otherwise moving an answer to another farm and plot could
    never be done, one field at a time."""
    if isinstance(answer.get(field_name), list):
        raise _refuse("A multi-choice answer can't be corrected here yet")
    choice_id = raw.strip()
    if not choice_id:
        raise _refuse("Corrected value must not be blank")
    try:
        choice, dependency = await detail.find_choice(session, field_name, choice_id)
    except LookupError:
        raise _refuse("This question has no list of choices to pick from") from None
    if choice is None:
        raise _refuse("Pick one of this question's choices")
    parent_answer = answer.get(dependency.parent_field) if dependency else None
    if (
        dependency is not None
        and parent_answer not in (None, "")
        and choice.parent_id is not None
        and choice.parent_id != str(parent_answer)
    ):
        raise _refuse(f"That choice doesn't belong to the {dependency.parent_field} in this answer")

    return choice_id, await _orphaned_by(session, field_name, choice_id, answer)


async def _orphaned_by(
    session: Session, field_name: str, choice_id: str, answer: dict[str, Any]
) -> dict[str, Any]:
    """The answers (field -> old value) that no longer fit once `field_name` is
    `choice_id`: its children that don't belong to the new choice, and then
    everything that depends on a cleared one (province -> district ->
    subdistrict), which has no parent left to belong to."""
    orphaned: dict[str, Any] = {}
    # (parent field, its new value; None once it is cleared)
    changed: list[tuple[str, str | None]] = [(field_name, choice_id)]
    while changed:
        parent, value = changed.pop(0)
        for child in await detail.children_of(session, parent):
            name = child.child_field
            old = answer.get(name)
            if name == field_name or name in orphaned or old in (None, "") or isinstance(old, list):
                continue
            if value is not None:
                try:
                    child_choice, _ = await detail.find_choice(session, name, str(old))
                except LookupError:
                    continue
                if child_choice is not None and child_choice.parent_id == value:
                    continue
            orphaned[name] = old
            changed.append((name, None))
    return orphaned


async def _rewrite_row(
    session: Session,
    response_id: UUID,
    values: dict[str, Any],
    questions: list[FormQuestion],
) -> None:
    """Carry a correction into the handler-table row the answer wrote, if it
    is known. A value the table refuses (a farm that is gone) is Invalid,
    named by the question's label, and nothing of the correction is kept."""
    row = await db.tasks.response_row(session, response_id)
    if row is None:
        return
    fields = {q.field_name for q in questions if q.field_name}
    try:
        await dissect.rewrite(session, row.handler, row.row_pk, values, fields)
    except AnswerRejectedByDatabase as error:
        label = next((q.label for q in questions if q.field_name == error.column), None)
        message = AnswerRejectedByDatabase.MESSAGES[error.reason]
        if label:
            message = f"'{label}' {message}"
        raise Invalid(message, fields={"value": message}) from error


async def correct(
    session: Session,
    actor: Actor,
    form_id: UUID,
    response_id: UUID,
    field_name: str,
    body: CorrectionIn,
) -> ReviewFieldOut:
    """Fix one field of one answer and return it as the review table now shows
    it. The answer's row is locked while it is rewritten, and its audit row
    is written in the same transaction: a correction never lands without
    its record. Old and new values live in that table, not in the logs."""
    require(actor, "update:response:all")
    if actor.user_id is None:
        raise Forbidden("A user is required")
    form = await _form(session, form_id)
    all_questions = await db.forms.form_questions(session, form_id)
    question = next(
        (q for q in _review_questions(all_questions) if q.field_name == field_name), None
    )
    if question is None:
        message = f"Unknown field '{field_name}' for this task"
        raise Invalid(message, fields={"fieldName": message})
    if not coercion.is_editable(question.input_type):
        message = f"Fields of type {question.input_type} cannot be corrected here"
        raise Invalid(message, fields={"fieldName": message})

    async with transaction(session):
        found = await db.tasks.response_of_task(session, form.task_id, response_id, lock=True)
        if found is None:
            raise ResponseNotFound()
        if not isinstance(found.answer, dict):
            message = "This response has no answer data to correct"
            raise Invalid(message, fields={"value": message})
        old = found.answer.get(field_name)
        orphaned: dict[str, Any] = {}
        if coercion.is_choice(question.input_type):
            new: Any
            new, orphaned = await _choice_correction(session, field_name, body.value, found.answer)
        else:
            new = coercion.coerce(question.input_type or "VARCHAR", body.value, old)
        cleared = dict.fromkeys(orphaned)
        await db.tasks.set_answer(
            session, response_id, {**found.answer, field_name: new, **cleared}
        )
        await _rewrite_row(session, response_id, {field_name: new, **cleared}, all_questions)
        now = clock.utc_now_naive()
        reason = body.reason if body.reason and body.reason.strip() else None
        await db.tasks.log_correction(
            session,
            response_id=response_id,
            field_name=field_name,
            old_value=coercion.display(old),
            new_value=coercion.display(new),
            corrected_by=actor.user_id,
            reason=reason,
            corrected_at=now,
        )
        # Each cleared dependent answer gets its own audit row, saying why.
        for child, child_old in orphaned.items():
            await db.tasks.log_correction(
                session,
                response_id=response_id,
                field_name=child,
                old_value=coercion.display(child_old),
                new_value=None,
                corrected_by=actor.user_id,
                reason=f"cleared: {field_name} changed, and this no longer fits it",
                corrected_at=now,
            )
    # Field name only: old and new values live in response_correction_log.
    events.record(
        "answer_corrected",
        category="research",
        user_id=actor.user_id,
        roles=actor.roles,
        form_id=form_id,
        props={"field": field_name, "cleared": len(orphaned), "reason_given": reason is not None},
    )
    events.complete_flow(
        "review_correct", user_id=actor.user_id, roles=actor.roles, form_id=form_id
    )
    sources = await _sources(session, form.task_id, [found], all_questions)
    labels: Labels = {}
    if coercion.is_choice(question.input_type):
        name = await detail.ref_label(session, field_name, str(new))
        if name is not None and name != str(new):  # as _labels: grade_code is its own name
            labels[(field_name, str(new))] = name
    return _field(question, new, sources.get(response_id, {}).get(field_name), labels)
