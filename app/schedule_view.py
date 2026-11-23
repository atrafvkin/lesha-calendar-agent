"""Deterministic daily projection. Model output never supplies event facts."""

from datetime import UTC, date, datetime, time, timedelta
from html import escape
from zoneinfo import ZoneInfo

from app.display import date_label, event_title
from app.task_blocks import is_task_block

SECTIONS = {"mine": "моё расписание", "olya": "расписание оли", "household": "домашний персонал"}


def day_bounds(day, timezone):
    tz = ZoneInfo(timezone)
    return (
        datetime.combine(day, time.min, tz),
        datetime.combine(day + timedelta(days=1), time.min, tz),
    )


def event_interval(event, timezone):
    def instant(value):
        if value.get("dateTime"):
            result = datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00"))
            if result.tzinfo is None:
                raise ValueError("offset required")
            return result
        return datetime.combine(date.fromisoformat(value["date"]), time.min, ZoneInfo(timezone))

    start, end = instant(event["start"]), instant(event["end"])
    if end.astimezone(UTC) <= start.astimezone(UTC):
        raise ValueError("invalid interval")
    return start, end


def project_event(event, calendar, timezone, day):
    if event.get("status") == "cancelled" or is_task_block(event):
        return None
    start, end = event_interval(event, calendar.get("timezone", timezone))
    left, right = day_bounds(day, timezone)
    if start >= right or end <= left:
        return None
    start, end = start.astimezone(ZoneInfo(timezone)), end.astimezone(ZoneInfo(timezone))
    original = event.get("originalStartTime", event["start"])
    identity = (
        event.get("iCalUID") or calendar["google_id"] + ":" + event["id"],
        original.get("dateTime", original.get("date")),
    )
    return dict(
        identity=identity,
        section=calendar["section"],
        title=(event.get("summary") or "без названия")[:180],
        start=start.isoformat(),
        end=end.isoformat(),
        all_day="date" in event["start"],
        link=event.get("htmlLink", ""),
        location=event.get("location", "")[:300],
        busy=event.get("transparency") != "transparent"
        and not any(
            a.get("self") and a.get("responseStatus") == "declined"
            for a in event.get("attendees", [])
        ),
    )


def overlap_pairs(events):
    mine = [e for e in events if e["section"] == "mine" and e["busy"]]
    result = []
    for i, first in enumerate(mine):
        for second in mine[i + 1 :]:
            if max(
                datetime.fromisoformat(first["start"]).astimezone(UTC),
                datetime.fromisoformat(second["start"]).astimezone(UTC),
            ) < min(
                datetime.fromisoformat(first["end"]).astimezone(UTC),
                datetime.fromisoformat(second["end"]).astimezone(UTC),
            ):
                result.append((first, second))
    return result


def render_schedule(
    day,
    timezone,
    events,
    unavailable=(),
    note="",
    tasks=None,
    tasks_unavailable=False,
    sections=None,
):
    sections = SECTIONS if sections is None else sections
    lines = [f"<b>сегодня, {date_label(day)}</b>"]
    left, right = day_bounds(day, timezone)
    for section, title in sections.items():
        lines.extend(["", f"<b>{escape(title)}</b>"])
        rows = sorted(
            (e for e in events if e["section"] == section),
            key=lambda e: (e["start"], e["end"], e["title"]),
        )
        if section in unavailable:
            lines.append("⚠ часть календарей недоступна; расписание неполное")
        if not rows and section not in unavailable:
            lines.append("событий нет")
        for item in rows:
            start, end = datetime.fromisoformat(item["start"]), datetime.fromisoformat(item["end"])
            period = (
                "весь день"
                if item["all_day"]
                else f"{max(start, left):%H:%M}–{min(end, right):%H:%M}"
            )
            if not item["all_day"] and end >= right:
                period = period.rsplit("–", 1)[0] + "–24:00"
            if not item["all_day"] and start < left:
                period += " (со вчера)"
            if not item["all_day"] and end > right:
                period += " (до завтра)"
            title = event_title(item["title"], item["link"])
            lines.append(f"{period} · {title}")
    count = len(overlap_pairs(events))
    if count:
        lines.extend(["", f"⚠ пересечения в моём расписании: {count}"])
    if note:
        lines.extend(["", escape(note)])
    if tasks is not None:
        lines.extend(["", "<b>задачи</b>"])
        if tasks_unavailable:
            lines.append("⚠ часть задач недоступна")
        if not tasks and not tasks_unavailable:
            lines.append("задач нет")
        lines.extend("• " + escape(title) for title in tasks)
    result = "\n".join(lines)
    # Do not truncate through HTML or silently omit events.
    if len(result) > 4000:
        result = (
            f"<b>сегодня, {date_label(day)}</b>\n"
            "расписание не помещается в одно сообщение. "
            "открой календарь для полного списка."
        )
        for section, title in sections.items():
            count = sum(e["section"] == section for e in events)
            result += f"\n\n<b>{escape(title)}</b>\nсобытий: {count}"
            if section in unavailable:
                result += "; часть данных недоступна"
        if tasks is not None:
            result += f"\n\n<b>задачи</b>\nзадач: {len(tasks)}"
            if tasks_unavailable:
                result += " (список неполный)"
    return result
