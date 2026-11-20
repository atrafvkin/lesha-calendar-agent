"""One real image call, before implementing ingestion. No Telegram/Google/DB writes."""

import asyncio
import base64
import json
from pathlib import Path

from openai import AsyncOpenAI

from app.config import Settings
from app.parser import PROMPT, ParsedEvent


async def main():
    cfg = Settings()
    image = Path("/app/probe.png")
    context = {
        "text": "извлеки одну встречу из изображения",
        "received_at": "2026-11-21T00:30:00+03:00",
        "reference_at": None,
        "source_kind": "image",
        "timezone_snapshot": "Europe/Moscow",
        "default_duration_minutes": 60,
        "calendars": [
            {"id": 7, "title": "тесты календарного агента", "purpose": "", "description": ""}
        ],
    }
    content = [
        {"type": "input_text", "text": json.dumps(context, ensure_ascii=False)},
        {
            "type": "input_image",
            "detail": "high",
            "image_url": "data:image/png;base64," + base64.b64encode(image.read_bytes()).decode(),
        },
    ]
    async with AsyncOpenAI(
        api_key=cfg.openai_api_key.get_secret_value(), timeout=40, max_retries=0
    ) as client:
        response = await client.responses.parse(
            model=cfg.openai_model,
            instructions=PROMPT,
            input=[{"role": "user", "content": content}],
            text_format=ParsedEvent,
            reasoning={"effort": "low"},
            max_output_tokens=1400,
            store=False,
        )
    if response.status != "completed" or response.output_parsed is None:
        raise RuntimeError("incomplete_visual_result")
    parsed = response.output_parsed.model_dump()
    proof = {
        "model": response.model,
        "detail": "high",
        "parsed": parsed,
        "usage": response.usage.model_dump() if response.usage else {},
        "google_writes": 0,
    }
    Path("/tmp/stage4b-probe-result.json").write_text(json.dumps(proof, ensure_ascii=False))
    print(json.dumps(proof, ensure_ascii=False), flush=True)
    assert parsed["intent"] == "single"
    assert parsed["date"] == "2026-11-28" and parsed["start_time"] == "03:10"
    assert parsed["duration_minutes"] == 30 and parsed["calendar_id"] == 7
    print("visual_probe_passed", flush=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print("visual_probe_failed:" + type(exc).__name__, flush=True)
        raise SystemExit(1) from None
