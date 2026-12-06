"""Load test for the LINE side of backend-hub (docs-and-plan#363-#366).

Needs loadtest/line_stub.py running, backend-hub pointed at it, and the data
from seed_line.py (loadtest/LINE.md). Plain asyncio + httpx, not Locust: each
conversation step depends on what the bot sent back, which is read from the
stub, and the time that counts is when the reply reaches "LINE".

    python loadtest/line_load.py chat  --users 20 --rounds 3
    python loadtest/line_load.py slow  --users 10
    python loadtest/line_load.py liff  --users 20 --rounds 5
    python loadtest/line_load.py cron  --reset-db <DSN>
    python loadtest/line_load.py burst --users 30

--api / --stub default to 127.0.0.1:8766 / :8900. The channel secret, cron
secret and service key come from LINE_CHANNEL_SECRET, CRON_SECRET and
CHATBOT_SERVICE_KEY (the target's own values), plus VERCEL_BYPASS for a
protected preview. Each run is logged in loadtest/runs-line/.
"""

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

SEEDED = Path(__file__).with_name("line_users.json")
TIMES: dict[str, list[float]] = defaultdict(list)
ERRORS: dict[str, int] = defaultdict(int)
NOTES: list[str] = []
REPLY_TIMEOUT = 90.0


class Stub:
    """Follows the stub's records, so a caller can wait for "its" message."""

    def __init__(self, url: str) -> None:
        self.client = httpx.AsyncClient(base_url=url, timeout=30)
        self.records: list[dict] = []
        self.cursor = 0
        self.lock = asyncio.Lock()
        # Stub clock minus this machine's clock, taken off every record's time.
        self.offset = 0.0

    async def calibrate(self, samples: int = 5) -> None:
        """Reply and push times compare two clocks, so measure how far apart they are."""
        found = []
        for _ in range(samples):
            token = uuid.uuid4().hex
            before = time.time()
            await self.client.post(
                "/v2/bot/message/reply", json={"replyToken": token, "messages": []}
            )
            after = time.time()
            record = await self.wait("replyToken", token)
            if record is not None:
                # wait() already took the current offset (0) off.
                found.append((after - before, record["at"] - (before + after) / 2))
        if found:
            # The quickest round trip gives the tightest estimate.
            self.offset = min(found)[1]
            for record in self.records:
                record["at"] -= self.offset

    async def refresh(self) -> None:
        async with self.lock:
            data = (await self.client.get("/_records", params={"since": self.cursor})).json()
            self.cursor = data["next"]
            for record in data["records"]:
                record["at"] -= self.offset
            self.records += data["records"]

    async def wait(self, key: str, value: str, after: int = 0) -> dict | None:
        deadline = time.monotonic() + REPLY_TIMEOUT
        while time.monotonic() < deadline:
            await self.refresh()
            for record in self.records[after:]:
                if record["payload"].get(key) == value:
                    return record
            await asyncio.sleep(0.05)
        return None

    async def configure(self, **values: float) -> None:
        await self.client.post("/_config", json=values)


class Farmer:
    def __init__(self, api: httpx.AsyncClient, stub: Stub, line_user_id: str) -> None:
        self.api, self.stub, self.line_user_id = api, stub, line_user_id

    def event(self, kind: str, **extra: object) -> dict:
        return {
            "type": kind,
            "mode": "active",
            "timestamp": int(time.time() * 1000),
            "source": {"type": "user", "userId": self.line_user_id},
            "webhookEventId": uuid.uuid4().hex,
            "deliveryContext": {"isRedelivery": False},
            "replyToken": uuid.uuid4().hex,
            **extra,
        }

    def text(self, text: str) -> dict:
        message = {"type": "text", "id": uuid.uuid4().hex, "text": text, "quoteToken": "q"}
        return self.event("message", message=message)

    def postback(self, data: str) -> dict:
        return self.event("postback", postback={"data": data})

    async def deliver(self, step: str, *events: dict) -> None:
        body = json.dumps({"destination": "Uloadtest", "events": list(events)})
        secret = os.environ["LINE_CHANNEL_SECRET"].encode()
        signature = base64.b64encode(hmac.new(secret, body.encode(), hashlib.sha256).digest())
        started = time.perf_counter()
        try:
            r = await self.api.post(
                "/line/webhook",
                content=body,
                headers={"X-Line-Signature": signature.decode()},
            )
            r.raise_for_status()
        except httpx.HTTPError as exc:
            ERRORS[f"ack: {step}"] += 1
            NOTES.append(f"{step}: webhook {type(exc).__name__}")
            return
        TIMES[f"ack: {step}"].append(time.perf_counter() - started)

    async def say(self, step: str, event: dict) -> str:
        """Delivers one event and returns the reply it got, as JSON text."""
        sent = time.time()
        await self.deliver(step, event)
        record = await self.stub.wait("replyToken", event["replyToken"])
        if record is None or record["failed"]:
            ERRORS[f"reply: {step}"] += 1
            return ""
        TIMES[f"reply: {step}"].append(record["at"] - sent)
        return json.dumps(record["payload"], ensure_ascii=False)


def _data(reply: str, action: str) -> str | None:
    found = re.search(rf'"data": "({action}:[^"]*)"', reply)
    return found.group(1) if found else None


async def _conversation(farmer: Farmer, task: dict, date_text: str) -> None:
    """เริ่ม -> pick a task -> two answers -> confirm (then the diary)."""
    await farmer.say("start keyword", farmer.text("เริ่ม"))
    start = f"start:{task['task_id']}:{task['form_id']}:{task['handler']}"
    reply = await farmer.say("start task", farmer.postback(start))
    if offer := _data(reply, "start_autofill:no"):
        reply = await farmer.say("decline autofill", farmer.postback(offer))
    await farmer.say("answer number", farmer.text("12.5"))
    reply = await farmer.say("answer date", farmer.text(date_text))
    confirm = _data(reply, "confirm")
    if confirm is None:
        ERRORS["conversation: no confirm button"] += 1
        return
    await _confirm(farmer, confirm, "confirm", "push: diary")


async def _confirm(farmer: Farmer, confirm: str, step: str, push: str) -> None:
    before = len(farmer.stub.records)
    sent = time.time()
    reply = await farmer.say(step, farmer.postback(confirm))
    # A rejected submit answers with the confirm button again, and no diary follows.
    if not reply or _data(reply, "confirm"):
        ERRORS[f"{step}: not saved"] += 1
        return
    diary = await farmer.stub.wait("to", farmer.line_user_id, after=before)
    if diary is None:
        ERRORS[push] += 1
    else:
        TIMES[push].append(diary["at"] - sent)


async def chat(args, api, stub, seeded) -> None:
    async def one(index: int, user: dict) -> None:
        farmer = Farmer(api, stub, user["line_user_id"])
        for turn in range(args.rounds):
            task = seeded["tasks"][(index + turn) % len(seeded["tasks"])]
            await _conversation(farmer, task, "2026-01-15")
        await farmer.say("free text", farmer.text("วันนี้ต้องทำอะไรบ้าง"))
        await farmer.say("follow", farmer.event("follow", follow={"isUnblocked": False}))
        location = {
            "type": "location",
            "id": uuid.uuid4().hex,
            "latitude": 13.7,
            "longitude": 100.5,
        }
        await farmer.say("location", farmer.event("message", message=location))
        sticker = {
            "type": "sticker",
            "id": uuid.uuid4().hex,
            "packageId": "1",
            "stickerId": "1",
            "stickerResourceType": "STATIC",
            "quoteToken": "q",
        }
        await farmer.say("sticker", farmer.event("message", message=sticker))
        await Farmer(api, stub, f"U{uuid.uuid4().hex}").say(
            "unlinked", farmer.text("เริ่ม") | {"replyToken": uuid.uuid4().hex}
        )

    await asyncio.gather(*(one(i, u) for i, u in enumerate(seeded["users"][: args.users])))
    await _batch(args, api, stub, seeded)
    await _duplicates(api, stub, seeded)


async def _to_confirm(farmer: Farmer, task: dict) -> str:
    """เริ่ม -> pick a task -> two answers; returns the confirmation summary."""
    await farmer.say("start keyword", farmer.text("เริ่ม"))
    start = f"start:{task['task_id']}:{task['form_id']}:{task['handler']}"
    reply = await farmer.say("start task", farmer.postback(start))
    if offer := _data(reply, "start_autofill:no"):
        reply = await farmer.say("decline autofill", farmer.postback(offer))
    await farmer.say("answer number", farmer.text("12.5"))
    return await farmer.say("answer date", farmer.text("2026-01-15"))


async def buttons(args, api, stub, seeded) -> None:
    """The buttons the chat scenario doesn't press: edit, cancel and multi-choice."""
    choice_task = seeded.get("choice_task")

    async def one(index: int, user: dict) -> None:
        farmer = Farmer(api, stub, user["line_user_id"])
        task = seeded["tasks"][index % len(seeded["tasks"])]

        reply = await _to_confirm(farmer, task)
        if edit := _data(reply, "edit"):
            picker = await farmer.say("edit", farmer.postback(edit))
            if pick := _data(picker, "edit_pick"):
                await farmer.say("edit pick", farmer.postback(pick))
                reply = await farmer.say("edited answer", farmer.text("13"))
                if confirm := _data(reply, "confirm"):
                    await _confirm(farmer, confirm, "confirm", "push: diary")
                else:
                    ERRORS["edit: no confirm button"] += 1
            else:
                ERRORS["edit: nothing to pick"] += 1
        else:
            ERRORS["edit: no button"] += 1

        reply = await _to_confirm(farmer, task)
        if cancel := _data(reply, "cancel"):
            await farmer.say("cancel", farmer.postback(cancel))
        else:
            ERRORS["cancel: no button"] += 1

        if choice_task is None:
            ERRORS["multi-choice: seed again to get the task"] += 1
            return
        start = "start:{task_id}:{form_id}:{handler}".format(**choice_task)
        reply = await farmer.say("start choice task", farmer.postback(start))
        if offer := _data(reply, "start_autofill:no"):
            reply = await farmer.say("decline autofill", farmer.postback(offer))
        toggles = list(dict.fromkeys(re.findall(r'"data": "(multi_toggle:[^"]*)"', reply)))
        if len(toggles) < 2:
            ERRORS["multi-choice: no picker"] += 1
            return
        for data in toggles[:2]:
            reply = await farmer.say("multi toggle", farmer.postback(data))
        done = _data(reply, "multi_done")
        reply = await farmer.say("multi done", farmer.postback(done)) if done else ""
        if not (confirm := _data(reply, "confirm")):
            ERRORS["multi-choice: no confirm button"] += 1
            return
        # One row per ticked choice. A "done" button only follows when more can be added.
        reply = await farmer.say("confirm choices", farmer.postback(confirm))
        if finish := _data(reply, "finish_multi"):
            await farmer.say("finish multi", farmer.postback(finish))
        elif "บันทึกข้อมูลเรียบร้อย" not in reply:
            ERRORS["multi-choice: not saved"] += 1

    await asyncio.gather(*(one(i, u) for i, u in enumerate(seeded["users"][: args.users])))


async def _batch(args, api, stub, seeded) -> None:
    """Five events in one delivery: are they handled one after another?"""
    farmer = Farmer(api, stub, seeded["users"][0]["line_user_id"])
    events = [farmer.text("เริ่ม") for _ in range(5)]
    sent = time.time()
    await farmer.deliver("5 events", *events)
    for number, event in enumerate(events, 1):
        if record := await stub.wait("replyToken", event["replyToken"]):
            TIMES[f"reply: event {number} of 5"].append(record["at"] - sent)


async def _duplicates(api, stub, seeded) -> None:
    """A redelivered answer and a double-tapped confirm."""
    farmer = Farmer(api, stub, seeded["users"][-1]["line_user_id"])
    task = seeded["tasks"][0]
    reply = await farmer.say(
        "start task",
        farmer.postback(f"start:{task['task_id']}:{task['form_id']}:{task['handler']}"),
    )
    if offer := _data(reply, "start_autofill:no"):
        await farmer.say("decline autofill", farmer.postback(offer))
    answer = farmer.text("7")
    first = await farmer.say("answer number", answer)
    again = answer | {"deliveryContext": {"isRedelivery": True}, "replyToken": uuid.uuid4().hex}
    second = await farmer.say("redelivered answer", again)
    NOTES.append(
        "redelivered text event: "
        + ("handled again (second reply sent)" if second else "ignored")
        + ("" if not first or not second else f"; second reply: {second[:200]}")
    )
    reply = await farmer.say("answer date", farmer.text("2026-01-16"))
    if confirm := _data(reply, "confirm"):
        taps = [farmer.postback(confirm), farmer.postback(confirm)]
        await asyncio.gather(*(farmer.say("double confirm", t) for t in taps))


async def slow(args, api, stub, seeded) -> None:
    """The same slow paths with a fast, slow, over-timeout and failing LLM."""
    users = seeded["users"][: args.users]
    for label, delay, errors in (
        ("fast", 0.5, 0.0),
        ("slow", 4.0, 0.0),
        ("over timeout", 30.0, 0.0),
        ("failing", 0.5, 1.0),
    ):
        await stub.configure(llm_delay=delay, llm_error_rate=errors)

        async def one(index: int, user: dict, label: str = label) -> None:
            farmer = Farmer(api, stub, user["line_user_id"])
            # Clear any open conversation: เริ่ม pauses it.
            await farmer.say("start keyword", farmer.text("เริ่ม"))
            await farmer.say(f"{label}: free text (intent)", farmer.text("อยากกรอกข้อมูล"))
            task = seeded["tasks"][index % len(seeded["tasks"])]
            start = f"start:{task['task_id']}:{task['form_id']}:{task['handler']}"
            reply = await farmer.say("start task", farmer.postback(start))
            if offer := _data(reply, "start_autofill:no"):
                await farmer.say("decline autofill", farmer.postback(offer))
            await farmer.say("answer number", farmer.text("3"))
            reply = await farmer.say(
                f"{label}: date in words (parse)", farmer.text("เมื่อสิบห้าเดือนก่อน")
            )
            if not _data(reply, "confirm"):
                reply = await farmer.say("answer date", farmer.text("2026-01-15"))
            if confirm := _data(reply, "confirm"):
                await _confirm(farmer, confirm, f"{label}: confirm", f"push: {label}: diary")

        await asyncio.gather(*(one(i, u) for i, u in enumerate(users)))
    await stub.configure(llm_delay=1.0, llm_error_rate=0.0)


async def _timed(name: str, call) -> httpx.Response | None:
    started = time.perf_counter()
    try:
        response = await call
    except httpx.HTTPError as exc:
        ERRORS[name] += 1
        NOTES.append(f"{name}: {type(exc).__name__}")
        return None
    TIMES[name].append(time.perf_counter() - started)
    if response.status_code >= 400:
        ERRORS[name] += 1
        NOTES.append(f"{name}: HTTP {response.status_code} {response.text[:150]}")
    return response


async def liff(args, api, stub, seeded) -> None:
    async def one(index: int, user: dict) -> None:
        id_token = f"stub:{user['line_user_id']}"
        login = await _timed(
            "POST /auth/line/login",
            api.post("/api/v1/auth/line/login", json={"id_token": id_token}),
        )
        if index < len(seeded["unlinked"]):
            link = {
                "id_token": f"stub:U{uuid.uuid4().hex}",
                "username": seeded["unlinked"][index],
                "password": seeded["password"],
            }
            await _timed("POST /auth/line/link", api.post("/api/v1/auth/line/link", json=link))
        if login is None or login.status_code != 200:
            return
        ours = {"Authorization": f"Bearer {login.json()['access_token']}"}
        lines = {"Authorization": f"Bearer {id_token}"}
        task = seeded["tasks"][index % len(seeded["tasks"])]
        for _ in range(args.rounds):
            await _timed(
                "GET /line/liff/tasks (our token)", api.get("/line/liff/tasks", headers=ours)
            )
            await _timed(
                "GET /line/liff/tasks (LINE token)", api.get("/line/liff/tasks", headers=lines)
            )
            await _timed(
                "POST /line/liff/tasks/{id}/start",
                api.post(f"/line/liff/tasks/{task['task_id']}/start", json={}, headers=ours),
            )

    await asyncio.gather(*(one(i, u) for i, u in enumerate(seeded["users"][: args.users])))


async def cron(args, api, stub, seeded) -> None:
    """Reminders for every linked farmer, then again, then two at once."""
    auth = {"Authorization": f"Bearer {os.environ['CRON_SECRET']}"}

    async def reminders(name: str) -> int:
        await stub.refresh()
        before = len(stub.records)
        queries = await _queries(args.reset_db, reset=True)
        await _timed(name, api.get("/internal/cron/reminders", headers=auth))
        queries = await _queries(args.reset_db)
        await stub.refresh()
        calls = [r for r in stub.records[before:] if r["kind"] == "multicast"]
        count = sum(len(r["payload"]["to"]) for r in calls if not r["failed"])
        failed = sum(1 for r in calls if r["failed"])
        NOTES.append(
            f"{name}: {len(calls)} multicast calls ({failed} failed), {count} messages delivered"
            + ("" if queries is None else f", {queries} database statements")
        )
        return count

    # An earlier burst or cron run today leaves nothing to send, so forget it first.
    if args.reset_db:
        await _clear_log(args.reset_db, seeded)
    await stub.configure(line_error_rate=1.0)
    await reminders("reminders, LINE failing")
    await stub.configure(line_error_rate=0.0)
    await reminders("reminders, retry")
    await reminders("reminders, already sent")
    if args.reset_db:
        await _clear_log(args.reset_db, seeded)
        await stub.configure(line_fail_every=2)
        await reminders("reminders, every 2nd call fails")
        await stub.configure(line_fail_every=0)
        await reminders("reminders, after partial failure")
        await _clear_log(args.reset_db, seeded)
        await stub.configure(line_delay=1.0)
        a, b = await asyncio.gather(
            reminders("reminders, overlap A"), reminders("reminders, overlap B")
        )
        await stub.configure(line_delay=0.1)
        NOTES.append(f"two overlapping runs delivered {max(a, b)} messages in total")
    await _timed(
        "pause-idle-conversations", api.get("/internal/cron/pause-idle-conversations", headers=auth)
    )
    await _timed("recurrence", api.post("/internal/cron/recurrence", headers=auth))
    ids = [u["user_id"] for u in seeded["users"]]
    key = {"X-Service-Key": os.environ["CHATBOT_SERVICE_KEY"]}
    for size in sorted({1, min(100, len(ids)), len(ids)}):
        await _timed(
            f"POST /service/notifications ({size} users)",
            api.post(
                "/service/notifications", json={"user_ids": ids[:size], "message": "t"}, headers=key
            ),
        )


async def _clear_log(dsn: str, seeded: dict) -> None:
    """Forgets that today's reminders were sent, for the seeded tasks only."""
    import asyncpg

    db = await asyncpg.connect(dsn)
    try:
        await db.execute(
            "DELETE FROM notify.reminder_log WHERE task_id = ANY($1::uuid[])",
            [t["task_id"] for t in seeded["tasks"]],
        )
    finally:
        await db.close()


async def _slowest(dsn: str, *, reset: bool = False) -> list[str]:
    """The statements that took the most time since the reset, from pg_stat_statements."""
    import asyncpg

    db = await asyncpg.connect(dsn)
    try:
        await db.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        if reset:
            await db.execute("SELECT pg_stat_statements_reset()")
            return []
        rows = await db.fetch(
            "SELECT calls, mean_exec_time, total_exec_time, query FROM pg_stat_statements"
            " WHERE query NOT ILIKE '%pg_stat_statements%'"
            " ORDER BY total_exec_time DESC LIMIT 8"
        )
        return [
            f"query: {r['calls']} calls, mean {r['mean_exec_time']:.1f} ms,"
            f" total {r['total_exec_time']:.0f} ms: `{' '.join(r['query'].split())[:160]}`"
            for r in rows
        ]
    except asyncpg.PostgresError as exc:
        return [f"query statistics unavailable: {type(exc).__name__}"]
    finally:
        await db.close()


async def _queries(dsn: str | None, *, reset: bool = False) -> int | None:
    """Statements run since the last reset, from pg_stat_statements; None when
    there is no DSN or the extension isn't available."""
    if not dsn:
        return None
    import asyncpg

    db = await asyncpg.connect(dsn)
    try:
        await db.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        if reset:
            await db.execute("SELECT pg_stat_statements_reset()")
            return 0
        return await db.fetchval(
            "SELECT coalesce(sum(calls), 0)::int FROM pg_stat_statements"
            " WHERE query NOT ILIKE '%pg_stat_statements%'"
        )
    except asyncpg.PostgresError:
        return None
    finally:
        await db.close()


async def burst(args, api, stub, seeded) -> None:
    """The reminder goes out and everyone it reached answers at once."""
    auth = {"Authorization": f"Bearer {os.environ['CRON_SECRET']}"}
    await _timed("reminders", api.get("/internal/cron/reminders", headers=auth))

    async def one(index: int, user: dict) -> None:
        farmer = Farmer(api, stub, user["line_user_id"])
        await _conversation(farmer, seeded["tasks"][index % len(seeded["tasks"])], "2026-01-15")

    await asyncio.gather(*(one(i, u) for i, u in enumerate(seeded["users"][: args.users])))


def write_log(args, seconds: float, body: str) -> None:
    """One file per run plus a line in the index. Only the target's host name is
    recorded: no secret, token or password."""
    folder = Path(__file__).with_name("runs-line")
    folder.mkdir(exist_ok=True)
    now = datetime.now(UTC)
    name = f"{now:%Y-%m-%dT%H%M%SZ}-{args.scenario}.md"
    host = urlsplit(args.api).hostname
    title = f"{args.scenario}: {args.users} users, {seconds:.0f} s, {host}"
    (folder / name).write_text(f"## {title}\n\n{body}\n", encoding="utf-8", newline="\n")
    with (folder / "LOG.md").open("a", encoding="utf-8", newline="\n") as log:
        errors = sum(ERRORS.values())
        log.write(f"- {now:%Y-%m-%d %H:%M} UTC, {title}, {errors} errors: [{name}]({name})\n")


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def report() -> str:
    lines = [
        "| Step | n | errors | p50 ms | p95 ms | p99 ms | max ms |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name in sorted(set(TIMES) | set(ERRORS)):
        values = TIMES.get(name) or [0.0]
        cells = [_percentile(values, q) for q in (0.5, 0.95, 0.99)] + [max(values)]
        timing = " | ".join(f"{v * 1000:,.0f}" for v in cells)
        lines.append(f"| {name} | {len(TIMES.get(name, []))} | {ERRORS.get(name, 0)} | {timing} |")
    return "\n".join(lines + [""] + [f"- {note}" for note in dict.fromkeys(NOTES)])


async def run(args) -> None:
    seeded = json.loads(SEEDED.read_text(encoding="utf-8"))
    stub = Stub(args.stub)
    limits = httpx.Limits(max_connections=500)
    # A Vercel preview behind Vercel Authentication needs its bypass secret.
    bypass = os.environ.get("VERCEL_BYPASS")
    headers = {"x-vercel-protection-bypass": bypass} if bypass else {}
    async with httpx.AsyncClient(
        base_url=args.api, timeout=120, limits=limits, headers=headers
    ) as api:
        await stub.calibrate()
        NOTES.append(f"stub clock minus this machine's: {stub.offset * 1000:+,.0f} ms (corrected)")
        started = time.monotonic()
        scenarios = {
            "chat": chat,
            "buttons": buttons,
            "slow": slow,
            "liff": liff,
            "cron": cron,
            "burst": burst,
        }
        if args.query_stats:
            await _slowest(args.query_stats, reset=True)
        await scenarios[args.scenario](args, api, stub, seeded)
        if args.query_stats:
            NOTES.extend(await _slowest(args.query_stats))
    await stub.client.aclose()
    seconds = time.monotonic() - started
    body = report()
    write_log(args, seconds, body)
    print(f"## {args.scenario}: {args.users} users, {seconds:.0f} s\n")
    print(body)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("scenario", choices=["chat", "buttons", "slow", "liff", "cron", "burst"])
    parser.add_argument("--api", default="http://127.0.0.1:8766")
    parser.add_argument("--stub", default="http://127.0.0.1:8900")
    parser.add_argument("--users", type=int, default=20)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--query-stats", help="DSN: list the statements that took the most time")
    parser.add_argument(
        "--reset-db", help="cron: DSN, to clear the send log, overlap runs and count statements"
    )
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
