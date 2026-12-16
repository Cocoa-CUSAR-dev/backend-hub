"""Saving a confirmed chat answer.

The same function the mobile app's POST /tasks calls (`tasks.answers.submit`),
called in-process. The caller is the person the conversation belongs to,
loaded as an Actor, so the service's permission check (`create:response:own`,
database V35) and its rules apply exactly as they do in the app: the whole
answer is validated before anything is written, then the answer and its
handler-table row are saved together.

It runs in the CALLER'S session and does not commit. `service.confirm_conversation`
holds a FOR UPDATE lock on the conversation for the whole confirm; a commit
would release it and let a second confirm send the same rows again, so the
answer is saved in a savepoint and committed with the conversation's own
status. It used to open a session of its own instead, which took a second
pool connection while the first was held: with more confirms in flight than
the pool holds, every one waited for a second connection until the pool timed
out, and the answers were not saved (docs-and-plan#368).

A failure surfaces as the service's own error (Forbidden, NotFound, Invalid,
HandlerNotSupported), with only the savepoint rolled back. The callers already
treat HandlerNotSupported as permanent and any other error as "nothing was
saved, tapping confirm again retries".

`flow_id` is the conversation id: the chat's fill_form attempt in the event
log, as X-Flow-Id is for the apps. Its events are collected by the webhook
handler (router._handle_event) and written when it ends, in a session of
their own, after this one has been released.
"""

from uuid import UUID

from src.auth.service import load_actor
from src.database import Session
from src.system_log import events
from src.tasks import answers
from src.tasks.schemas import TaskSubmission


async def submit_task(
    submission: TaskSubmission, *, session: Session, flow_id: UUID | None = None
) -> None:
    async with events.flow_scope(flow_id, "line"):
        actor = await load_actor(session, UUID(submission.user_id), "line")
        await answers.submit(
            session, actor, UUID(submission.task_id), submission.answer, commit=False
        )
