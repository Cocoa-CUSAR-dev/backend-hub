import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import BaseModel

from src.exceptions import LLMUnavailable
from src.llm import client
from src.llm.client import complete, extract_slots, generate_follow_up

# The real one: tests/conftest.py turns preload off for every other test.
_preload = client.preload


class _FarmSlots(BaseModel):
    farm_name: str | None = None
    plot_id: str | None = None


def _mock_completion(content: str) -> MagicMock:
    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(content=content))]
    return response


async def test_extract_slots_parses_the_model_response_into_the_schema() -> None:
    response = _mock_completion('{"farm_name": "สวนทดสอบ", "plot_id": null}')
    with patch("src.llm.client._acompletion", new=AsyncMock(return_value=response)):
        result = await extract_slots("ฉันทำงานที่สวนทดสอบ", _FarmSlots)

    assert result.farm_name == "สวนทดสอบ"
    assert result.plot_id is None


async def test_extract_slots_sends_instructions_as_system_message_and_a_timeout() -> None:
    response = _mock_completion('{"farm_name": null, "plot_id": null}')
    mock = AsyncMock(return_value=response)
    with patch("src.llm.client._acompletion", new=mock):
        await extract_slots("ข้อความ", _FarmSlots, instructions="be careful")

    kwargs = mock.await_args.kwargs
    assert kwargs["messages"][0] == {"role": "system", "content": "be careful"}
    assert kwargs["messages"][1] == {"role": "user", "content": "ข้อความ"}
    assert kwargs["timeout"] > 0


async def test_extract_slots_raises_llm_unavailable_on_provider_failure() -> None:
    with (
        patch(
            "src.llm.client._acompletion",
            new=AsyncMock(side_effect=TimeoutError("provider timed out")),
        ),
        pytest.raises(LLMUnavailable),
    ):
        await extract_slots("ข้อความ", _FarmSlots)


async def test_generate_follow_up_returns_the_models_text() -> None:
    response = _mock_completion("คุณทำกิจกรรมที่แปลงไหนครับ?")
    with patch("src.llm.client._acompletion", new=AsyncMock(return_value=response)):
        question = await generate_follow_up("plot_id", context="ฉันใส่ปุ๋ยวันนี้")

    assert question == "คุณทำกิจกรรมที่แปลงไหนครับ?"


async def test_generate_follow_up_raises_llm_unavailable_on_provider_failure() -> None:
    with (
        patch(
            "src.llm.client._acompletion",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
        pytest.raises(LLMUnavailable),
    ):
        await generate_follow_up("plot_id", context="ฉันใส่ปุ๋ยวันนี้")


async def test_complete_returns_the_stripped_text_with_timeout_and_retries() -> None:
    mock = AsyncMock(return_value=_mock_completion("  วันนี้ไปสวน \n"))
    with patch("src.llm.client._acompletion", new=mock):
        assert await complete("เกลา", timeout=20.0, retries=2) == "วันนี้ไปสวน"

    kwargs = mock.await_args.kwargs
    assert kwargs["messages"] == [{"role": "user", "content": "เกลา"}]
    assert 19.0 < kwargs["timeout"] <= 20.0


@pytest.mark.parametrize("content", ["", "   ", None])
async def test_complete_treats_no_text_as_unavailable(content: str | None) -> None:
    with (
        patch(
            "src.llm.client._acompletion",
            new=AsyncMock(return_value=_mock_completion(content)),  # type: ignore[arg-type]
        ),
        pytest.raises(LLMUnavailable),
    ):
        await complete("เกลา", timeout=1.0)


async def test_complete_turns_a_provider_error_into_unavailable() -> None:
    with (
        patch("src.llm.client._acompletion", new=AsyncMock(side_effect=RuntimeError)),
        pytest.raises(LLMUnavailable),
    ):
        await complete("เกลา", timeout=1.0)


# ---- the wait is bounded (docs-and-plan#373) -------------------------------


async def test_one_attempt_ends_at_its_timeout_and_the_client_does_not_retry() -> None:
    """The OpenAI client retried twice on its own: 3 x 6 s for a reply."""
    seen: dict[str, object] = {}

    async def never_answers(**kwargs: object) -> None:
        seen.update(kwargs)
        await asyncio.sleep(60)

    fake_litellm = SimpleNamespace(acompletion=never_answers)
    started = time.perf_counter()
    with patch("src.llm.client._litellm", fake_litellm), pytest.raises(TimeoutError):
        await client._acompletion(model="m", messages=[], timeout=0.2)

    assert time.perf_counter() - started < 1.0
    assert (seen["max_retries"], seen["num_retries"]) == (0, 0)


async def test_follow_up_has_a_timeout_too() -> None:
    mock = AsyncMock(return_value=_mock_completion("?"))
    with patch("src.llm.client._acompletion", new=mock):
        await generate_follow_up("plot_id", context="")

    assert mock.await_args.kwargs["timeout"] > 0


async def test_complete_retries_a_provider_error_within_its_time() -> None:
    mock = AsyncMock(side_effect=[RuntimeError("503"), _mock_completion("ได้แล้ว")])
    with (
        patch("src.llm.client._acompletion", new=mock),
        patch("src.llm.client._RETRY_PAUSE_SECONDS", 0.01),
    ):
        assert await complete("เกลา", timeout=20.0, retries=2) == "ได้แล้ว"

    first, second = (call.kwargs["timeout"] for call in mock.await_args_list)
    assert second < first


async def test_complete_spends_at_most_its_timeout_in_all() -> None:
    """A model that does not answer: one attempt uses the whole time and no
    retry starts after it (the diary took 3 x 20 s)."""

    async def until_timeout(*, timeout: float, **_: object) -> None:
        await asyncio.sleep(timeout)
        raise TimeoutError

    mock = AsyncMock(side_effect=until_timeout)
    started = time.perf_counter()
    with patch("src.llm.client._acompletion", new=mock), pytest.raises(LLMUnavailable):
        await complete("เกลา", timeout=0.5, retries=2)

    assert time.perf_counter() - started < 0.8
    assert mock.await_count == 1


async def test_complete_gives_up_when_too_little_time_is_left_to_retry() -> None:
    mock = AsyncMock(side_effect=RuntimeError("503"))
    with patch("src.llm.client._acompletion", new=mock), pytest.raises(LLMUnavailable):
        await complete("เกลา", timeout=1.0, retries=5)

    assert mock.await_count == 1


# ---- the import never runs on the event loop (docs-and-plan#370) -----------


async def test_litellm_is_imported_in_a_worker_thread() -> None:
    import threading

    where: list[str] = []
    fake = SimpleNamespace(acompletion=AsyncMock(return_value=_mock_completion("{}")))

    def import_module(name: str) -> object:
        where.append(threading.current_thread().name)
        return fake

    with (
        patch("src.llm.client._litellm", None),
        patch("src.llm.client.importlib.import_module", side_effect=import_module),
    ):
        await client._acompletion(model="m", messages=[], timeout=1.0)
        await client._acompletion(model="m", messages=[], timeout=1.0)

    assert len(where) == 1, "imported once, then reused"
    assert where[0] != threading.main_thread().name


async def test_the_loop_keeps_serving_while_litellm_is_imported() -> None:
    """A slow import (25-38 s on the laptop) must not stop other requests."""
    import time as _time

    fake = SimpleNamespace(acompletion=AsyncMock(return_value=_mock_completion("{}")))

    def slow_import(_name: str) -> object:
        _time.sleep(0.5)  # blocking, like a real import
        return fake

    finished: list[float] = []
    started = _time.perf_counter()

    async def other_request() -> None:
        await asyncio.sleep(0.05)
        finished.append(_time.perf_counter() - started)

    with (
        patch("src.llm.client._litellm", None),
        patch("src.llm.client.importlib.import_module", side_effect=slow_import),
    ):
        llm_call = asyncio.create_task(client._acompletion(model="m", messages=[], timeout=1.0))
        await asyncio.sleep(0)  # the LLM call starts its import first
        await other_request()
        await llm_call

    assert finished[0] < 0.3, "the other request waited for the import"


def test_preload_starts_the_import_once_and_returns_at_once() -> None:
    import threading

    started: list[str] = []
    done = threading.Event()

    def import_module(name: str) -> object:
        started.append(name)
        done.set()
        return SimpleNamespace()

    with (
        patch("src.llm.client._litellm", None),
        patch("src.llm.client._preload_started", threading.Event()),
        patch("src.llm.client.importlib.import_module", side_effect=import_module),
    ):
        _preload()
        _preload()
        assert done.wait(2)

    assert started == ["litellm"]
