"""Reminder schedules: what the web-backend manages over HTTP, and which
schedules are due when the job runs. The SQL is in src/db/notify.py (and the
task title in src/db/tasks.py); this file only decides what goes together.
"""

from dataclasses import dataclass
from datetime import datetime, time
from uuid import UUID

from src import db
from src.actor import Actor, require
from src.database import Session, transaction
from src.db.notify import Recipient, ScheduleRow


@dataclass(frozen=True)
class DueReminder:
    schedule_id: UUID
    task_id: UUID
    task_title: str | None


async def due_reminders(session: Session, now_time: time) -> list[DueReminder]:
    """Active DAILY schedules whose time has already passed today, with the
    title of the task each is about (for the message text)."""
    due = await db.notify.due_schedules(session, now_time)
    briefs = await db.tasks.task_briefs(session, [d.task_id for d in due])
    return [
        DueReminder(
            d.schedule_id, d.task_id, briefs[d.task_id].title if d.task_id in briefs else None
        )
        for d in due
    ]


# Who may set up reminders: whoever may create forms (researchers, admins),
# since a reminder belongs to a form. The reminder routes (API migration map
# FORM-08..11) ask for the same key.
_MANAGE = "create:form:all"


async def create_schedule(
    session: Session,
    actor: Actor,
    *,
    task_id: UUID,
    time_of_day: time,
    created_by: UUID,
    recipients: list[Recipient],
) -> ScheduleRow:
    """Creates a DAILY schedule and returns what was actually saved: repeated
    recipient rules are collapsed, so the caller should trust this, not the
    request it sent.
    """
    require(actor, _MANAGE)
    async with transaction(session):
        schedule_id = await db.notify.create_schedule(
            session,
            task_id=task_id,
            time_of_day=time_of_day,
            created_by=created_by,
            recipients=recipients,
        )
    schedules = await db.notify.list_schedules_for_task(session, task_id)
    return next(s for s in schedules if s.schedule_id == schedule_id)


async def list_schedules(session: Session, actor: Actor, task_id: UUID) -> list[ScheduleRow]:
    require(actor, _MANAGE)
    return await db.notify.list_schedules_for_task(session, task_id)


async def update_schedule(
    session: Session,
    actor: Actor,
    schedule_id: UUID,
    *,
    time_of_day: time | None = None,
    is_active: bool | None = None,
    recipients: list[Recipient] | None = None,
) -> ScheduleRow:
    """Changes only what is passed; `recipients` replaces the whole list."""
    require(actor, _MANAGE)
    async with transaction(session):
        return await db.notify.update_schedule(
            session,
            schedule_id,
            time_of_day=time_of_day,
            is_active=is_active,
            recipients=recipients,
        )


async def someone_may_still_join(session: Session, task_id: UUID, now: datetime) -> bool:
    """Whether a task nobody owes right now could be owed later: it is aimed at
    a role and has not closed, so someone may yet get that role
    (docs-and-plan#348). Its schedules must stay on until then.
    """
    window = await db.tasks.task_window(session, task_id)
    if window is None or (window.close_at is not None and window.close_at < now):
        return False
    rules = await db.tasks.task_recipients(session, task_id)
    return any(kind == "ROLE" for kind, _ in rules)


async def users_owing_task(
    session: Session,
    task_id: UUID,
    now: datetime,
    schedule_id: UUID | None = None,
) -> list[UUID]:
    """LINE-reachable users who have not answered this task, while the task is
    inside its open/close window.

    With a `schedule_id`, also narrowed to the people that schedule is aimed
    at: anyone holding a targeted role, plus any individually targeted user. A
    schedule with no recipient rules -- every schedule created before
    recipients existed -- is aimed at everyone, so this behaves exactly as it
    always did for those.

    Only the people the task is for can owe it -- a reminder must never name
    a task the person cannot see. Same rule as the task list
    (db.tasks._VISIBLE_TO_USER): its assignees, plus whoever its recipient
    rules aim at now (someone who got the role after the task was made too,
    docs-and-plan#348); everyone when it has neither.

    Scoped to people with a linked LINE account on purpose: a LINE push is the
    only delivery channel in the MVP (ADR 0006), so users with no linked
    account are simply out of scope for a reminder -- not an error to report.
    """
    window = await db.tasks.task_window(session, task_id)
    if window is None:
        return []
    if (window.open_at is not None and window.open_at > now) or (
        window.close_at is not None and window.close_at < now
    ):
        return []

    candidates = set(await db.auth.line_linked_user_ids(session))
    candidates -= await db.tasks.responder_ids(session, task_id)

    assignees = set(await db.tasks.assignee_ids(session, task_id))
    task_rules = await db.tasks.task_recipients(session, task_id)
    if assignees or task_rules:
        aimed_at = assignees | {i for kind, i in task_rules if kind == "USER"}
        aimed_at |= await db.auth.user_ids_with_any_role(
            session, [i for kind, i in task_rules if kind == "ROLE"]
        )
        candidates &= aimed_at

    if schedule_id is not None:
        rules = await db.notify.recipients_of(session, schedule_id)
        if rules:
            targeted = {r.id for r in rules if r.type == "USER"}
            targeted |= await db.auth.user_ids_with_any_role(
                session, [r.id for r in rules if r.type == "ROLE"]
            )
            candidates &= targeted
    return list(candidates)
