"""Seed (and remove) what the LINE load test needs (docs-and-plan#362).

- N farmers with the farmer role, a farm, and a linked (fake) LINE account.
- M open tasks, each with a two-question form (weight, date) whose answers
  land in `agriculture.loadtest_line_answers`.
- One DAILY reminder schedule per task, already due.

    python loadtest/seed_line.py --db postgresql://user:pw@127.0.0.1:5433/loadtest --users 50
    python loadtest/seed_line.py --db ... --cleanup

Writes loadtest/line_users.json (gitignored: it holds a password). A database
that isn't on this machine needs --not-production. The reminder job messages
every linked account, so never run it against a database with real farmers.
"""

import argparse
import asyncio
import json
import secrets
import sys
import uuid
from pathlib import Path

import asyncpg
import bcrypt

OUT = Path(__file__).with_name("line_users.json")
PREFIX = "loadtest-line"
HANDLER = "loadtest_line_answers"
# A multiple-submit form with one OPTION question: LINE asks it with the multi-choice picker.
CHOICE_HANDLER = "loadtest_line_choices"


async def _register_handler(db: asyncpg.Connection, handler: str) -> None:
    """The migrated schema (V30) describes each handler; the test schema
    (tests/resources/schema.sql) has only the name."""
    migrated = await db.fetchval(
        "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'form'"
        " AND table_name = 'handler_registry' AND column_name = 'schema_name'"
    )
    columns, values = "handler", "$1"
    if migrated:
        columns += ", schema_name, table_name, label_th, description_th, category, frequency"
        values += ", 'agriculture', $1, 'load test', 'load test', 'garden', 'daily'"
    await db.execute(
        f"INSERT INTO form.handler_registry ({columns}) VALUES ({values}) ON CONFLICT DO NOTHING",
        handler,
    )


async def _seed_choice_task(db: asyncpg.Connection) -> dict:
    # The chat loads a field's choices from ref.<field minus _id>_constant.
    await db.execute(
        "CREATE TABLE IF NOT EXISTS ref.lt_choice_constant ("
        " lt_choice_id uuid DEFAULT gen_random_uuid() PRIMARY KEY, lt_choice_name varchar)"
    )
    await db.execute(
        "INSERT INTO ref.lt_choice_constant (lt_choice_name)"
        " SELECT 'ตัวเลือก ' || n FROM generate_series(1, 4) n"
    )
    await db.execute(
        f"CREATE TABLE IF NOT EXISTS agriculture.{CHOICE_HANDLER} ("
        " answer_id uuid DEFAULT gen_random_uuid() PRIMARY KEY, lt_choice_id uuid)"
    )
    await _register_handler(db, CHOICE_HANDLER)
    task_id = await db.fetchval(
        "INSERT INTO form.task (title, open_at)"
        " VALUES ($1, now() - interval '1 day') RETURNING task_id",
        f"{PREFIX} choices",
    )
    form_id = await db.fetchval(
        "INSERT INTO form.task_form (task_id, title, handler, is_multiple_submit)"
        " VALUES ($1, 'เลือกกิจกรรม', $2, true) RETURNING form_id",
        task_id,
        CHOICE_HANDLER,
    )
    section_id = await db.fetchval(
        "INSERT INTO form.section (form_id, title, sort_order)"
        " VALUES ($1, 'กิจกรรม', 1) RETURNING section_id",
        form_id,
    )
    await db.execute(
        "INSERT INTO form.question"
        " (section_id, field_name, input_type, is_mandatory, label, sort_order)"
        " VALUES ($1, 'lt_choice_id', 'OPTION', true, 'กิจกรรมที่ทำ', 0)",
        section_id,
    )
    return {"task_id": str(task_id), "form_id": str(form_id), "handler": CHOICE_HANDLER}


async def seed(db: asyncpg.Connection, n_users: int, n_tasks: int) -> None:
    await db.execute(
        f"CREATE TABLE IF NOT EXISTS agriculture.{HANDLER} ("
        " answer_id uuid DEFAULT gen_random_uuid() PRIMARY KEY,"
        " lt_weight_kg numeric, lt_harvest_date date)"
    )
    await _register_handler(db, HANDLER)
    role_id = await db.fetchval("SELECT role_id FROM auth.role WHERE role_name = 'farmer'")
    if role_id is None:
        sys.exit("No 'farmer' role: run the database migrations first.")

    password = secrets.token_urlsafe(12)
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    users = []
    for i in range(n_users):
        username = f"{PREFIX}-{i}"
        line_user_id = f"U{uuid.uuid4().hex}"
        user_id = await db.fetchval(
            "INSERT INTO auth.user_account (username, password_hash) VALUES ($1, $2)"
            " RETURNING user_id",
            username,
            hashed,
        )
        await db.execute(
            "INSERT INTO auth.user_role (user_id, role_id) VALUES ($1, $2)", user_id, role_id
        )
        await db.execute(
            "INSERT INTO auth.line_identity (user_id, line_user_id) VALUES ($1, $2)",
            user_id,
            line_user_id,
        )
        users.append({"username": username, "user_id": str(user_id), "line_user_id": line_user_id})

    # Without a rule the chat takes any text and only the final submit rejects it.
    for field, kind in (("lt_weight_kg", "FLOAT"), ("lt_harvest_date", "DATE")):
        await db.execute(
            "INSERT INTO form.field_validation_rule (field_name, validation_rule)"
            " VALUES ($1, $2::jsonb) ON CONFLICT DO NOTHING",
            field,
            # The real schema refuses a rule without a message (database V16).
            json.dumps({"type": kind, "errorMessage": "ค่าไม่ถูกต้อง กรุณากรอกใหม่"}),
        )

    tasks = []
    for n in range(n_tasks):
        task_id = await db.fetchval(
            "INSERT INTO form.task (title, open_at)"
            " VALUES ($1, now() - interval '1 day') RETURNING task_id",
            f"{PREFIX} {n}",
        )
        form_id = await db.fetchval(
            "INSERT INTO form.task_form (task_id, title, handler)"
            " VALUES ($1, 'ชั่งน้ำหนัก', $2) RETURNING form_id",
            task_id,
            HANDLER,
        )
        section_id = await db.fetchval(
            "INSERT INTO form.section (form_id, title, sort_order)"
            " VALUES ($1, 'ผลผลิต', 1) RETURNING section_id",
            form_id,
        )
        for order, (field, kind, label) in enumerate(
            [("lt_weight_kg", "FLOAT", "น้ำหนัก (กก.)"), ("lt_harvest_date", "DATE", "วันที่เก็บ")]
        ):
            await db.execute(
                "INSERT INTO form.question"
                " (section_id, field_name, input_type, is_mandatory, label, sort_order)"
                " VALUES ($1, $2, $3, true, $4, $5)",
                section_id,
                field,
                kind,
                label,
                order,
            )
        await db.execute(
            "INSERT INTO notify.reminder_schedule"
            " (task_id, cadence, time_of_day, is_active, created_by)"
            " VALUES ($1, 'DAILY', '00:00', true, $2)",
            task_id,
            uuid.UUID(users[0]["user_id"]),
        )
        tasks.append({"task_id": str(task_id), "form_id": str(form_id), "handler": HANDLER})
    # Kept out of "tasks": it has no reminder, and the other scenarios don't answer it.
    choice_task = await _seed_choice_task(db)

    # Accounts with no LINE account yet, for /auth/line/link.
    unlinked = []
    for i in range(min(n_users, 50)):
        username = f"{PREFIX}-new-{i}"
        user_id = await db.fetchval(
            "INSERT INTO auth.user_account (username, password_hash) VALUES ($1, $2)"
            " RETURNING user_id",
            username,
            hashed,
        )
        await db.execute(
            "INSERT INTO auth.user_role (user_id, role_id) VALUES ($1, $2)", user_id, role_id
        )
        unlinked.append(username)

    OUT.write_text(
        json.dumps(
            {
                "password": password,
                "users": users,
                "unlinked": unlinked,
                "tasks": tasks,
                "choice_task": choice_task,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"seeded {len(users)} linked farmers and {len(tasks)} tasks -> {OUT}")


async def cleanup(db: asyncpg.Connection) -> None:
    users = "SELECT user_id FROM auth.user_account WHERE username LIKE 'loadtest-line-%'"
    tasks = "SELECT task_id FROM form.task WHERE title LIKE 'loadtest-line %'"
    forms = f"SELECT form_id FROM form.task_form WHERE task_id IN ({tasks})"
    sections = f"SELECT section_id FROM form.section WHERE form_id IN ({forms})"
    conversations = f"SELECT conversation_id FROM chat.conversation WHERE user_id IN ({users})"
    async with db.transaction():
        for statement in (
            f"DELETE FROM chat.conversation_answer WHERE conversation_id IN ({conversations})",
            f"DELETE FROM chat.conversation WHERE user_id IN ({users})",
            f"DELETE FROM notify.reminder_log WHERE user_id IN ({users})",
            f"DELETE FROM notify.reminder_schedule WHERE task_id IN ({tasks})",
            f"DELETE FROM form.diary_entry WHERE user_id IN ({users})",
            f"DELETE FROM form.response WHERE user_id IN ({users})",
            f"DELETE FROM form.question WHERE section_id IN ({sections})",
            f"DELETE FROM form.section WHERE form_id IN ({forms})",
            f"DELETE FROM form.task_form WHERE task_id IN ({tasks})",
            f"DELETE FROM form.task WHERE task_id IN ({tasks})",
            r"DELETE FROM form.field_validation_rule WHERE field_name LIKE 'lt\_%'",
            f"DELETE FROM auth.refresh_token WHERE user_id IN ({users})",
            f"DELETE FROM auth.line_identity WHERE user_id IN ({users})",
            f"DELETE FROM auth.user_role WHERE user_id IN ({users})",
            "DELETE FROM auth.user_account WHERE username LIKE 'loadtest-line-%'",
            f"DELETE FROM form.handler_registry WHERE handler IN ('{HANDLER}', '{CHOICE_HANDLER}')",
            f"DROP TABLE IF EXISTS agriculture.{HANDLER}",
            f"DROP TABLE IF EXISTS agriculture.{CHOICE_HANDLER}",
            "DROP TABLE IF EXISTS ref.lt_choice_constant",
        ):
            await db.execute(statement)
    OUT.unlink(missing_ok=True)
    print("removed the LINE load test data")


async def run(args: argparse.Namespace) -> None:
    db = await asyncpg.connect(args.db)
    try:
        if args.cleanup:
            await cleanup(db)
        else:
            # All or nothing, so a failed run leaves no half-made data behind.
            async with db.transaction():
                await seed(db, args.users, args.tasks)
    finally:
        await db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, help="asyncpg DSN (postgresql://...)")
    parser.add_argument("--users", type=int, default=50)
    parser.add_argument("--tasks", type=int, default=3)
    parser.add_argument("--cleanup", action="store_true")
    parser.add_argument("--not-production", action="store_true")
    args = parser.parse_args()
    local = any(host in args.db for host in ("@127.0.0.1", "@localhost"))
    if not local and not args.not_production:
        sys.exit("Refusing a remote database without --not-production.")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
