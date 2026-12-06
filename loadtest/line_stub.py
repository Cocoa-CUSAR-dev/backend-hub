"""A fake LINE Messaging API and a fake LLM, for load tests (docs-and-plan#362).

    uvicorn line_stub:app --app-dir loadtest --port 8900

Point backend-hub at it (loadtest/LINE.md):
    LINE_API_BASE_URL=http://127.0.0.1:8900
    LLM_MODEL=openai/stub  LLM_API_KEY=stub  OPENAI_API_BASE=http://127.0.0.1:8900/v1

Delay and failure rate are settable at start (env) and while running
(POST /_config), so one run can compare a fast, slow and failing provider.
Every call is recorded with its arrival time; GET /_records reads them.
"""

import asyncio
import json
import os
import random
import time
from itertools import count

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI()
CONFIG = {
    key: float(os.environ.get(f"STUB_{key.upper()}", default))
    for key, default in (
        ("line_delay", 0.1),
        ("line_error_rate", 0.0),
        ("llm_delay", 1.0),
        ("llm_error_rate", 0.0),
        ("line_fail_every", 0),  # every Nth LINE send fails (0 = none)
    )
}
RECORDS: list[dict] = []
SENDS = count(1)


async def _behave(service: str) -> JSONResponse | None:
    await asyncio.sleep(CONFIG[f"{service}_delay"])
    if random.random() < CONFIG[f"{service}_error_rate"]:
        return JSONResponse({"message": "stub failure"}, status_code=500)
    return None


def _record(kind: str, payload: dict, failed: bool) -> None:
    RECORDS.append({"kind": kind, "at": time.time(), "failed": failed, "payload": payload})


@app.post("/v2/bot/message/{kind}")
async def message(kind: str, request: Request):
    payload = await request.json()
    failure = await _behave("line")
    every = int(CONFIG["line_fail_every"])
    if every and next(SENDS) % every == 0:
        failure = JSONResponse({"message": "stub failure"}, status_code=500)
    _record(kind, payload, failure is not None)
    if failure:
        return failure
    return {} if kind == "multicast" else {"sentMessages": [{"id": str(len(RECORDS))}]}


@app.post("/oauth2/v2.1/verify")
async def verify(request: Request):
    """A stub ID token is `stub:<line user id>`."""
    form = await request.form()
    if failure := await _behave("line"):
        return failure
    token = str(form.get("id_token", ""))
    if not token.startswith("stub:"):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    return {"sub": token.removeprefix("stub:"), "name": "loadtest", "aud": form.get("client_id")}


@app.post("/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()
    failure = await _behave("llm")
    _record("llm", {}, failure is not None)
    if failure:
        return failure
    schema = json.dumps(body.get("response_format") or {})
    if "confidence" in schema:
        content = json.dumps({"intent": "show_tasks", "confidence": 0.95})
    elif "value" in schema:
        content = json.dumps({"value": "2026-01-15"})
    else:  # the diary polish: hand the prompt back, so no fact goes missing
        content = body["messages"][-1]["content"]
    return {
        "id": "stub",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": body.get("model", "stub"),
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
    }


@app.post("/_config")
async def configure(request: Request):
    global SENDS
    SENDS = count(1)
    CONFIG.update({k: float(v) for k, v in (await request.json()).items() if k in CONFIG})
    return CONFIG


@app.get("/_records")
async def records(since: int = 0):
    return {"next": len(RECORDS), "records": RECORDS[since:]}


@app.post("/_reset")
async def reset():
    RECORDS.clear()
    return {}
