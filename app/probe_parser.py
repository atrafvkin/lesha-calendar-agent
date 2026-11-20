"""Three synthetic, real API calls. No database, Telegram or Google writes."""

import asyncio
import json

from app.config import Settings
from app.parser import EventParser, ParseProblem


async def main():
    parser = EventParser(Settings())
    examples = [
        ("complete", "21 ноября 2026 в 15:30 на 45 минут встреча с дизайнером, календарь работа"),
        ("missing_time", "21 ноября 2026 встреча с дизайнером, календарь работа"),
        ("ambiguous_calendar", "21 ноября 2026 в 15:30 встреча с сашей"),
    ]
    for name, text in examples:
        context = {
            "text": text,
            "reference_at": "2026-11-20T12:00:00+03:00",
            "received_at": "2026-11-20T12:00:00+03:00",
            "timezone_snapshot": "Europe/Moscow",
            "source_kind": "text",
            "default_duration_minutes": 60,
            "calendars": [
                {"id": 1, "title": "работа", "purpose": "", "description": ""},
                {"id": 2, "title": "личное", "purpose": "", "description": ""},
            ],
        }
        try:
            parsed, usage = await parser.parse(context)
        except ParseProblem as exc:
            print(json.dumps({"case": name, "error": exc.kind}))
            raise SystemExit(1) from None
        print(json.dumps({"case": name, "parsed": parsed, **usage}, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
