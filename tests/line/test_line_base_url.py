"""LINE_API_BASE_URL (load tests only, docs-and-plan#362)."""

import pytest
from linebot.v3.messaging import AsyncApiClient, Configuration
from pydantic import ValidationError

from src.config import Settings, settings
from src.line import client


async def test_messaging_calls_use_the_configured_base_url(monkeypatch):
    monkeypatch.setattr(settings, "LINE_API_BASE_URL", "http://stub.test")
    async with AsyncApiClient(Configuration(access_token="t")) as api:
        assert client._messaging(api).line_base_path == "http://stub.test"


def test_production_refuses_a_changed_base_url():
    with pytest.raises(ValidationError):
        Settings(ENVIRONMENT="production", LINE_API_BASE_URL="http://stub.test")
