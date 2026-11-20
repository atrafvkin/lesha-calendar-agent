import json

import httpx
import pytest
import respx
from pydantic import SecretStr

from app.parser import EventParser, ParseProblem


@pytest.mark.asyncio
async def test_missing_key_has_safe_error(settings):
    with pytest.raises(ParseProblem, match="not_configured"):
        await EventParser(settings).parse({"text": "synthetic"})


@pytest.mark.asyncio
@respx.mock
async def test_structured_request_is_bounded_and_error_never_exposes_key(settings):
    settings.openai_api_key = SecretStr("test-only-never-real")
    route = respx.post("https://api.openai.com/v1/responses").mock(
        return_value=httpx.Response(429, json={"error": {"message": "rate limited"}})
    )
    with pytest.raises(ParseProblem, match="api_error") as exc:
        await EventParser(settings).parse(
            {
                "text": "synthetic",
                "received_at": "2026-11-20T12:00:00+03:00",
                "reference_at": "2026-11-20T12:00:00+03:00",
                "timezone_snapshot": "Europe/Moscow",
                "source_kind": "text",
                "default_duration_minutes": 60,
                "calendars": [],
            }
        )
    assert str(exc.value) == "api_error"
    assert route.call_count == 1
    body = json.loads(route.calls[0].request.content)
    assert body["store"] is False
    assert body["max_output_tokens"] == 1400
    assert body["model"] == settings.openai_model
    assert body["text"]["format"]["strict"] is True
    schema = body["text"]["format"]["schema"]
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
    assert "tools" not in body


@pytest.mark.asyncio
@respx.mock
async def test_unbounded_input_is_rejected_before_api(settings):
    settings.openai_api_key = SecretStr("test-only-never-real")
    with pytest.raises(ParseProblem, match="invalid_input"):
        await EventParser(settings).parse({"text": "x" * 4001, "entire_chat": []})
    assert len(respx.calls) == 0
