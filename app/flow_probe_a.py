"""Fixed real-model checks, no Telegram input and no Google writes."""

import argparse
import asyncio
import json

from app.calendar_choice import choose_calendar
from app.config import Settings
from app.event_rules import NeedsField, resolve_draft
from app.image_dates import VISUAL_PROMPT, VisualEvent, guard_visual
from app.parser import PROMPT, EventParser


async def main(kind):
    parser = EventParser(Settings())
    texts = {
        "morning": "Поставь встречу, сон сегодня с девяти до десяти утра "
        "в мой персональный календарь",
        "evening": "Поставь встречу, сон сегодня с девяти до десяти вечера "
        "в мой персональный календарь",
        "lunch": "Сегодня после обеда отвезти компьютер в ремонт",
        "repair": "Реконструкция переписки, не настоящее изображение. "
        "Заголовок: Алексей | ремонт пк. "
        "Под датой «21 ноября» я в 23:15: «завтра могу привезти в районе обеда, ты как?». "
        "Собеседник в 23:21: «Давай часам к 2 было бы нормуль». "
        "Далее под «Сегодня» я в 00:51: «супер, напиши только свой адрес».",
    }
    calendars = [
        dict(id=1, title="[леша] - personal", purpose="личные дела владельца", description=""),
        dict(id=2, title="[леша] - work", purpose="рабочие встречи владельца", description=""),
        dict(id=3, title="family", purpose="семейные дела", description=""),
    ]
    context = dict(
        text=texts[kind],
        received_at="2026-11-22T08:00:00+03:00",
        reference_at="2026-11-22T08:00:00+03:00",
        source_kind="voice" if kind != "repair" else "image",
        origin_kind="direct",
        timezone_snapshot="Europe/Moscow",
        default_duration_minutes=60,
        calendars=calendars,
    )
    provenance = None
    if kind == "repair":
        source = dict(
            context,
            image_sources=[
                dict(
                    caption="",
                    reference_at=context["reference_at"],
                    received_at=context["received_at"],
                    origin_kind="direct",
                )
            ],
        )
        raw, meta = await parser._request(
            json.dumps(source, ensure_ascii=False), VisualEvent, PROMPT + VISUAL_PROMPT
        )
        parsed, provenance = guard_visual(
            raw,
            [dict(caption="", reference_at=context["reference_at"])],
            "Europe/Moscow",
            received_at=context["received_at"],
        )
    else:
        parsed, meta = await parser.parse(context)
    choose_calendar(parsed, context, calendars, 1)
    error = None
    try:
        resolved = resolve_draft(parsed, context, calendars)
    except NeedsField as exc:
        resolved = None
        error = exc.field
    expected = {
        "morning": ("09:00", "10:00"),
        "evening": ("21:00", "22:00"),
        "repair": ("14:00", "15:00"),
    }
    if kind == "lunch":
        valid = error == "time"
    else:
        begin, end = expected[kind]
        valid = bool(
            resolved
            and resolved["start"] == f"2026-11-22T{begin}:00+03:00"
            and resolved["end"] == f"2026-11-22T{end}:00+03:00"
            and parsed["calendar_id"] == 1
            and parsed["summary"].strip()
            and "поставь" not in parsed["summary"].casefold()
        )
        if kind == "repair":
            valid = (
                valid
                and resolved["duration_source"] == "default"
                and not parsed["exact_start"]
                and not provenance["unresolved_dates"]
            )
    print(
        json.dumps(
            dict(
                kind=kind,
                valid=valid,
                parsed=parsed,
                resolved=resolved,
                question=error,
                provenance=provenance,
                model=meta["model"],
                usage=meta["usage"],
            ),
            ensure_ascii=False,
        )
    )
    if not valid:
        raise ValueError("flow_a_probe_failed")


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("kind", choices=["morning", "evening", "repair", "lunch"])
    asyncio.run(main(cli.parse_args().kind))
