"""LIFF-authenticated routes for the farmer-facing to-do list screen
(docs-and-plan#176, US4-2) -- the real replacement for
src/line/temp_task_picker.py's keyword-triggered Quick Reply fallback (not
deleted yet; see that module's own docstring for why).

Both routes are reached from a plain HTTP call out of the LIFF webview, not
a LINE webhook event -- there is no reply_token here, which is why "start"
pushes its result (src.line.service.push_*) instead of replying, and is a
COSTED send unlike the free reply-token path router.py's "start" postback
uses for the same underlying logic.
"""

import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel

from src import db
from src.auth import tokens
from src.auth.service import load_actor
from src.chat import reuse, service
from src.chat.constants import ActiveSubstate
from src.chat.ui.schemas import QuickReplyOption
from src.config import settings
from src.database import Session, get_session
from src.db.forms import TaskForm
from src.exceptions import (
    InvalidLiffToken,
    LineAccountNotLinked,
    NotFound,
    Unauthorized,
    UpstreamServiceError,
)
from src.forms.detail import load_chat_form
from src.line import liff, parent_picker
from src.line.service import push_autofill_offer, push_confirm_prompt, push_text
from src.tasks import service as tasks_service
from src.tasks.client import fetch_last_answer
from src.tasks.schemas import TaskOut

router = APIRouter(prefix="/line/liff", tags=["liff"])
logger = logging.getLogger(__name__)

SessionDep = Annotated[Session, Depends(get_session)]


class ResolvedLiffUser(BaseModel):
    user_id: UUID
    line_user_id: str


async def resolve_liff_user(
    session: SessionDep,
    authorization: Annotated[str | None, Header()] = None,
) -> ResolvedLiffUser:
    """FastAPI dependency for the LIFF screens. Accepts either:
    - our own access token (from POST /api/v1/auth/line/login) -- the target:
      verified locally, no call to LINE; or
    - a raw LIFF ID token -- the old way, verified with LINE on every call.
      Kept until the LIFF front end switches to /auth/line/login.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise InvalidLiffToken("Missing bearer token")
    token = authorization.removeprefix("Bearer ")

    try:
        claims = tokens.read_access_token(token)
    except Unauthorized:
        claims = None
    if claims is not None:
        line_ids = await db.auth.line_user_ids_for(session, [claims.user_id])
        if claims.user_id not in line_ids:
            raise LineAccountNotLinked
        return ResolvedLiffUser(user_id=claims.user_id, line_user_id=line_ids[claims.user_id])

    if not settings.LIFF_ID:
        # Fail closed: an unconfigured LIFF_ID must never silently accept
        # every token as if it were a real channel.
        raise InvalidLiffToken("LIFF_ID is not configured")
    channel_id = liff.channel_id_from_liff_id(settings.LIFF_ID)
    liff_claims = await liff.verify_id_token(token, channel_id)
    line_user_id = liff_claims.get("sub")
    if not line_user_id:
        raise InvalidLiffToken("LIFF token had no sub claim")

    user_id = await db.auth.user_id_for_line(session, line_user_id)
    if user_id is None:
        raise LineAccountNotLinked

    return ResolvedLiffUser(user_id=user_id, line_user_id=line_user_id)


LiffUserDep = Annotated[ResolvedLiffUser, Depends(resolve_liff_user)]


@router.get("/tasks")
async def list_pending_tasks(liff_user: LiffUserDep, session: SessionDep) -> list[TaskOut]:
    """The to-do list itself: tasks.service.list_for, the function the mobile
    app's task list uses, minus the COMPLETED ones. "Pending" is this caller's
    notion; the service lists every task with its status, newest first, and a
    multiple-submit form never reaches COMPLETED, so it stays.
    """
    actor = await load_actor(session, liff_user.user_id, "liff")
    tasks: list[TaskOut] = []
    page = 0
    while True:
        rows = await tasks_service.list_for(
            session, actor, page=page, page_size=tasks_service.MAX_PAGE_SIZE
        )
        tasks += [t for t in rows if t.task_form_id is not None and t.status != "COMPLETED"]
        if len(rows) < tasks_service.MAX_PAGE_SIZE:
            return tasks
        page += 1


class StartTaskRequest(BaseModel):
    """Older LIFF pages still send task_form_id and handler from the GET /tasks
    response. Both are accepted and ignored: the form is always the task's own
    (docs-and-plan#354), so a hand-made request can't name another one.
    """

    task_form_id: UUID | None = None
    handler: str | None = None


class StartTaskResponse(BaseModel):
    pushed: bool


async def _visible_task_form(session: Session, user_id: UUID, task_id: UUID) -> TaskForm | None:
    """The task's own form, when the task is for this user (the task list's
    rule) and has a form the chat can fill; None otherwise."""
    if not await db.tasks.task_visible_to(session, user_id, task_id):
        return None
    task_form = await db.forms.form_of_task(session, task_id)
    if task_form is None or task_form.handler is None:
        return None
    return task_form


@router.post("/tasks/{task_id}/start")
async def start_task(
    task_id: UUID,
    body: StartTaskRequest,
    liff_user: LiffUserDep,
    session: SessionDep,
) -> StartTaskResponse:
    """One-tap "open": resumes an existing conversation for this task, or
    starts a fresh one -- exactly router.py's _handle_postback "start"
    branch, ported to push instead of reply since there's no reply_token
    from a plain HTTP call. Mirrors that branch's structure closely on
    purpose, to keep the two easy to compare when one changes.

    Doesn't handle the autofill "yes/no" follow-up itself -- once
    push_autofill_offer is sent, the farmer answers by tapping its Postback
    button in the chat, which router.py's existing "start_autofill" branch
    already handles via its own fresh reply_token. Only the offer itself
    needed a push twin here.
    """
    user_id = liff_user.user_id
    to = liff_user.line_user_id
    task_form = await _visible_task_form(session, user_id, task_id)
    if task_form is None or task_form.handler is None:
        raise NotFound("No form for this task")
    task_form_id = task_form.form_id
    handler = task_form.handler

    existing = await service.find_resumable_conversation(session, user_id=user_id, task_id=task_id)
    if existing is not None:
        form = await load_chat_form(session, str(existing.task_form_id))
        reply = await service.resume_conversation(session, conversation=existing, form=form)
        await _push(to, reply)
        return StartTaskResponse(pushed=True)

    form = await load_chat_form(session, str(task_form_id))
    parent_kind = await parent_picker.kind_for_handler(session, handler)
    parent_choices = None
    if parent_kind is not None:
        if not parent_picker.has_picker(parent_kind):
            await push_text(to, parent_picker.UNSUPPORTED_PROMPT)
            return StartTaskResponse(pushed=True)
        parent_choices = await parent_picker.choices_for(session, parent_kind, user_id)
        if not parent_choices:
            await push_text(to, parent_picker.EMPTY_PROMPT[parent_kind])
            return StartTaskResponse(pushed=True)
    else:
        try:
            last_answer = await fetch_last_answer(user_id=str(user_id), handler=handler)
        except UpstreamServiceError:
            logger.warning(
                "fetch_last_answer failed for handler=%s on LIFF start -- starting fresh, no offer",
                handler,
                exc_info=True,
            )
            last_answer = None
        if last_answer is not None:
            preview = ""
            try:
                offer_questions = service.questions_from_form(form)
                sanitized_preview = await reuse.sanitize_for_autofill(last_answer, offer_questions)
                preview = reuse.format_autofill_preview(sanitized_preview, offer_questions)
            except UpstreamServiceError:
                logger.warning(
                    "sanitize_for_autofill failed for handler=%s while building the LIFF "
                    "offer preview -- showing the offer without one",
                    handler,
                    exc_info=True,
                )
            await push_autofill_offer(
                to,
                task_id=str(task_id),
                task_form_id=str(task_form_id),
                handler=handler,
                preview=preview,
            )
            return StartTaskResponse(pushed=True)

    reply = await service.start_conversation(
        session,
        user_id=user_id,
        task_id=task_id,
        task_form_id=task_form_id,
        form=form,
        parent_kind=parent_kind,
        parent_choices=parent_choices,
    )
    await _push(to, reply)
    return StartTaskResponse(pushed=True)


async def _push(to: str, reply: service.ConversationReply) -> None:
    """Push equivalent of router.py's _reply -- same three-way branch
    (AWAITING_CONFIRMATION / has choices / plain text), just push_* instead
    of reply_*. See _reply's own docstring for why each branch exists.
    """
    if reply.substate == ActiveSubstate.AWAITING_CONFIRMATION:
        await push_confirm_prompt(to, reply.text, reply.conversation_id)
        return

    if not reply.choices:
        await push_text(to, reply.text)
        return

    quick_reply = [QuickReplyOption(label=c.label[:20], text=c.label) for c in reply.choices[:13]]
    await push_text(to, reply.text, quick_reply=quick_reply)
