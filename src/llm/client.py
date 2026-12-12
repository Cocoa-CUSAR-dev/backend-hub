"""LiteLLM wrapper -- the LLM has two distinct jobs here, not one (see the
`LLMConversation` state machine in target-architecture.md #4):
  1. extract_slots() -- pull structured fields out of the farmer's free text
  2. generate_follow_up() -- author the next question in natural language
     when some required slots are still missing
plus complete(), a plain prompt -> text call (the daily diary's polish).

Both go through this one client so the provider/model is swappable in one
place (ADR 0004).

litellm is imported on the first call, not with this module: importing it
(with openai, aiohttp and huggingface_hub behind it) takes ~7 s, and every
route paid that on a cold start although only the chatbot uses the LLM
(docs-and-plan#326). The import runs in a worker thread: on the event loop
it stopped every other request for its whole length (25-38 s on a laptop,
docs-and-plan#370). preload() starts it early, when the chat first needs it
to be ready.

Every call is one attempt bounded by its `timeout`, whatever the client
underneath does (docs-and-plan#373). The OpenAI client retries twice on its
own, so a model that never answered kept a farmer waiting 3 x 6 s for a
reply, and the diary 3 x 20 s. complete() makes its own retries, inside its
total time.
"""

import asyncio
import importlib
import threading
from typing import Any, cast

from pydantic import BaseModel

from src.config import settings
from src.exceptions import LLMUnavailable

_litellm: Any = None
_preload_started = threading.Event()


def _import_litellm() -> Any:
    """Blocking, so only ever called in a worker thread. Two threads at once
    are fine: Python's import lock makes the second wait for the first."""
    global _litellm
    module = importlib.import_module("litellm")
    _litellm = module
    return module


def preload() -> None:
    """Start importing litellm in a background thread and return at once. A
    no-op once started. For code that will soon need the LLM (the LINE
    webhook), so the first call finds it ready or nearly so."""
    if _litellm is None and not _preload_started.is_set():
        _preload_started.set()
        threading.Thread(target=_import_litellm, name="import-litellm", daemon=True).start()


async def _load_litellm() -> Any:
    """litellm, imported in a worker thread the first time, never on the
    event loop. Not counted in a call's timeout: the model has not been
    asked yet."""
    if _litellm is not None:
        return _litellm
    return await asyncio.to_thread(_import_litellm)


async def _acompletion(*, timeout: float, **kwargs: Any) -> Any:
    """One litellm.acompletion attempt, over after `timeout` seconds at most.
    Imports litellm the first time it's needed."""
    litellm = await _load_litellm()
    async with asyncio.timeout(timeout):
        return await litellm.acompletion(timeout=timeout, max_retries=0, num_retries=0, **kwargs)


async def extract_slots[SchemaT: BaseModel](
    text: str, schema: type[SchemaT], *, instructions: str | None = None
) -> SchemaT:
    """Extract whatever `schema`'s fields can be found in `text`.

    `instructions`, when given, is sent as a system message telling the model
    what it is extracting and how to format it.

    Fields the model can't find should come back unset (None) on the schema,
    not raise -- "some slots missing" is a normal, successful result. Only
    genuine provider failure/timeout should raise LLMUnavailable.
    """
    messages = [{"role": "user", "content": text}]
    if instructions:
        messages.insert(0, {"role": "system", "content": instructions})
    try:
        response = await _acompletion(
            model=settings.LLM_MODEL,
            api_key=settings.LLM_API_KEY,
            messages=messages,
            response_format=schema,
            timeout=settings.LLM_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 -- provider errors are intentionally broad here
        raise LLMUnavailable from exc

    content = response.choices[0].message.content
    return schema.model_validate_json(content)


async def generate_follow_up(missing_field: str, context: str) -> str:
    """Ask the LLM to author a natural-language question for one missing slot.

    This is the piece that fixes the earlier bug in this design: the guided
    fallback used to just re-ask a static question in a bare loop. When the
    LLM is healthy, it composes the question instead -- see GuidedFlow vs.
    LLMConversation in target-architecture.md #4.
    """
    prompt = (
        f"Given this conversation so far:\n{context}\n\n"
        f"Write one short, natural follow-up question in Thai asking the farmer "
        f"for: {missing_field}. Just the question, nothing else."
    )
    try:
        response = await _acompletion(
            model=settings.LLM_MODEL,
            api_key=settings.LLM_API_KEY,
            messages=[{"role": "user", "content": prompt}],
            timeout=settings.LLM_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001
        raise LLMUnavailable from exc

    # LiteLLM's response model isn't strictly typed here (Any) -- same trust
    # in the provider's shape extract_slots above already relies on.
    return cast(str, response.choices[0].message.content)


# complete() gives up on a retry with less time than this left, and pauses
# between attempts (a busy model usually answers a few seconds later).
_SHORTEST_ATTEMPT_SECONDS = 2.0
_RETRY_PAUSE_SECONDS = 1.0


async def complete(prompt: str, *, timeout: float, retries: int = 0) -> str:
    """The model's plain-text answer to one prompt, stripped, within `timeout`
    seconds IN ALL. `retries` are extra attempts after a provider error, each
    given the time left; a model that does not answer uses the whole time in
    its first attempt. Raises LLMUnavailable on failure, timeout or an empty
    answer."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    attempt = 0
    while True:
        try:
            response = await _acompletion(
                model=settings.LLM_MODEL,
                api_key=settings.LLM_API_KEY,
                messages=[{"role": "user", "content": prompt}],
                timeout=end - loop.time(),
            )
            break
        except Exception as exc:  # noqa: BLE001 -- provider errors are intentionally broad here
            attempt += 1
            too_late = end - loop.time() < _SHORTEST_ATTEMPT_SECONDS + _RETRY_PAUSE_SECONDS
            if attempt > retries or too_late:
                raise LLMUnavailable from exc
            await asyncio.sleep(_RETRY_PAUSE_SECONDS)
    text = cast(str | None, response.choices[0].message.content)
    if not text or not text.strip():
        raise LLMUnavailable("the model answered with no text")
    return text.strip()
