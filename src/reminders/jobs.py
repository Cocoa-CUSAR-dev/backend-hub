"""The actual job bodies. Kept separate from scheduler.py so they're plain,
directly-testable async functions with no APScheduler-specific plumbing.
"""

import logging
from datetime import datetime

from src import db
from src.clock import bangkok_now
from src.database import Session, async_session_maker, transaction
from src.line.service import multicast_text_batched
from src.reminders import service

logger = logging.getLogger(__name__)


def _reminder_text(task_title: str | None) -> str:
    task = task_title or "งานที่ค้างอยู่"
    return f'⏰ อย่าลืมบันทึก "{task}" นะครับ\nพิมพ์ "เริ่ม" เพื่อดูงานที่ต้องทำ'


async def check_and_send_reminders() -> None:
    """Runs every 15 minutes (see scheduler.py). Idempotency is the persisted
    notify.reminder_log table, never in-memory state -- ADR 0006. Safe to run
    late, or twice: a user already logged for a task today is skipped.

    Two runs must not overlap, though (docs-and-plan#372): the log is written
    after the multicast, so a second run that starts while the first is still
    sending finds nobody logged and sends everything again. The load test
    sent 600 messages instead of 300 that way. A run holds a database lock
    for its whole length, on a connection of its own (the run commits its
    work as it goes, and a commit would release a lock held on that
    session); a run that finds it taken leaves the work to the one holding it.
    """
    async with async_session_maker() as lock_session, lock_session.begin():
        if not await db.notify.try_lock_reminder_run(lock_session):
            logger.info("reminder check skipped: another run is still going")
            return
        async with async_session_maker() as session:
            await _run_reminder_check(session, bangkok_now())


async def _run_reminder_check(session: Session, now: datetime) -> None:
    due = await service.due_reminders(session, now.time())
    if not due:
        return

    naive_now = now.replace(tzinfo=None)  # form.task timestamps are tz-naive
    # Dedup window: everything sent since midnight today, in the scheduler's own
    # timezone. record_reminders writes sent_at in this same frame, so the
    # comparison doesn't depend on the database session's timezone.
    day_start = naive_now.replace(hour=0, minute=0, second=0, microsecond=0)
    for reminder in due:
        owing = await service.users_owing_task(
            session, reminder.task_id, naive_now, schedule_id=reminder.schedule_id
        )
        if not owing:
            if await service.someone_may_still_join(session, reminder.task_id, naive_now):
                continue
            # Nobody left who hasn't submitted this task -- turn the
            # schedule off instead of checking it again every day forever.
            # (web-app UI: "farmer completed the task" auto-deactivate.)
            async with transaction(session):
                await db.notify.deactivate_schedule(session, reminder.schedule_id)
            logger.info(
                "reminder schedule=%s deactivated -- nobody owes task=%s anymore",
                reminder.schedule_id,
                reminder.task_id,
            )
            continue

        done_today = await db.notify.already_reminded_since(session, reminder.task_id, day_start)
        targets = [uid for uid in owing if uid not in done_today]
        if not targets:
            continue

        id_map = await db.auth.line_user_ids_for(session, targets)
        line_id_to_user = {id_map[uid]: uid for uid in targets if uid in id_map}
        line_user_ids = list(line_id_to_user)

        succeeded_line_ids, failed_line_ids = await multicast_text_batched(
            line_user_ids, _reminder_text(reminder.task_title)
        )
        succeeded_users = [line_id_to_user[lid] for lid in succeeded_line_ids]
        failed_users = [line_id_to_user[lid] for lid in failed_line_ids]

        # Two separate log calls, not one status for the whole batch --
        # a later chunk failing must not retroactively mark an earlier,
        # already-delivered chunk as failed too (or vice versa). Logging
        # failed_users as status='failed' (rather than skipping them) is
        # what lets already_reminded_since's status='sent' filter correctly
        # allow a retry on the next tick instead of silently giving up.
        async with transaction(session):
            if succeeded_users:
                await db.notify.record_reminders(
                    session,
                    task_id=reminder.task_id,
                    user_ids=succeeded_users,
                    status="sent",
                    sent_at=naive_now,
                )
            if failed_users:
                await db.notify.record_reminders(
                    session,
                    task_id=reminder.task_id,
                    user_ids=failed_users,
                    status="failed",
                    sent_at=naive_now,
                )
        logger.info(
            "reminder task=%s sent=%d failed=%d",
            reminder.task_id,
            len(succeeded_users),
            len(failed_users),
        )
