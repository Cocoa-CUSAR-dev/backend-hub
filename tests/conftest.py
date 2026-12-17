"""Sets dummy env vars BEFORE any `src` import happens -- src/config.py
builds its Settings object at import time, so real values (or at least
placeholders) must exist before `import src.main` runs anywhere, including
in CI with no real .env file.
"""

import os
from collections.abc import AsyncGenerator

import pytest
from httpx import ASGITransport, AsyncClient

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("CHATBOT_SERVICE_KEY", "test-service-key")
os.environ.setdefault("CRON_SECRET", "test-cron-secret")
os.environ.setdefault("JWT_KEY", "test-jwt-key-that-is-at-least-32-bytes-long")
os.environ.setdefault("LINE_CHANNEL_SECRET", "test-secret")
os.environ.setdefault("LINE_CHANNEL_ACCESS_TOKEN", "test-token")
# Most tests use fake farm/plot choices with no agriculture.farmer_farm rows
# behind them, so they run unscoped; the US2-13 scoping tests switch to
# "farmer" explicitly. Production defaults to "farmer" (src/config.py).
os.environ.setdefault("PLOT_SCOPE_MODE", "all")

from src.main import app  # noqa: E402 -- must come after the env vars above


@pytest.fixture
async def client() -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest.fixture(scope="session", autouse=True)
async def _close_line_clients() -> AsyncGenerator[None, None]:
    """The app closes its kept LINE clients on shutdown (docs-and-plan#369);
    tests never shut the app down, so this does it at the end of the run."""
    yield
    from src.line import client as line_client  # noqa: PLC0415 -- after the env vars

    await line_client.close()


@pytest.fixture(autouse=True)
def _no_litellm_preload(monkeypatch: pytest.MonkeyPatch) -> None:
    """The LINE webhook starts importing litellm in a thread (llm.client.preload,
    docs-and-plan#370). Tests mock the LLM, so the real import would only cost
    time and fill the log with its warnings; tests/llm covers preload itself."""
    monkeypatch.setattr("src.llm.client.preload", lambda: None)
