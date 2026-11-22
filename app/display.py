"""Shared human date/interval rendering; no model-generated markup."""

from datetime import UTC, date, datetime, timedelta

from app.db import now
from app.event_rules import zone
from app.time_display import timezone_label

MONTHS = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")


def date_label(value, reference=None):
    day = date.fromisoformat(value) if isinstance(value, str) else value
    year = (reference or now()).year
    return (
        f"{day.day} {MONTHS[day.month - 1]}"
        + (f" {day.year}" if day.year != year else "")
        + f" ({WEEKDAYS[day.weekday()]})"
    )


def interval_label(start, end):
    if start.date() == end.date():
        return f"{start:%H:%M}–{end:%H:%M}"
    return f"{date_label(start.date())}, {start:%H:%M} → {date_label(end.date())}, {end:%H:%M}"


def plural(number, one, few, many):
    return (
        one
        if number % 10 == 1 and number % 100 != 11
        else few
        if 2 <= number % 10 <= 4 and not 12 <= number % 100 <= 14
        else many
    )


def duration_label(start, end):
    value = int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() // 60)
    hours, minutes = divmod(value, 60)
    parts = []
    if hours:
        parts.append(f"{hours} {plural(hours, 'час', 'часа', 'часов')}")
    if minutes or not parts:
        parts.append(f"{minutes} {plural(minutes, 'минута', 'минуты', 'минут')}")
    return " ".join(parts)


def known_details(parsed, payload, show_timezone=True):
    lines = []
    day = parsed.get("date")
    if day:
        try:
            lines.append("дата: " + date_label(day))
        except ValueError:
            pass
    elif parsed.get("partial_date"):
        parts = parsed["partial_date"].split(".")
        try:
            lines.append(f"дата: {int(parts[0])} {MONTHS[int(parts[1]) - 1]}")
        except (ValueError, IndexError):
            pass
    clock = parsed.get("start_time")
    if clock:
        try:
            tz = zone(
                parsed.get("timezone")
                if parsed.get("timezone_explicit")
                else payload.get("timezone_snapshot", "Europe/Moscow")
            )
            start = datetime.fromisoformat((day or "2000-01-01") + "T" + clock).replace(tzinfo=tz)
            if parsed.get("end_time"):
                end = datetime.fromisoformat(
                    (parsed.get("end_date") or day or "2000-01-01") + "T" + parsed["end_time"]
                ).replace(tzinfo=tz)
            else:
                end = (
                    start.astimezone(UTC)
                    + timedelta(
                        minutes=parsed.get("duration_minutes")
                        or payload.get("default_duration_minutes", 60)
                    )
                ).astimezone(tz)
            lines.append("время: " + interval_label(start, end))
            if end > start:
                lines.append(
                    "продолжительность: "
                    + duration_label(start, end)
                    + (
                        " (по умолчанию)"
                        if not parsed.get("end_time") and parsed.get("duration_minutes") is None
                        else ""
                    )
                )
            if not parsed.get("exact_start"):
                lines.append("время ориентировочное")
            if show_timezone and parsed.get("timezone_explicit"):
                selected = timezone_label(payload.get("timezone_snapshot"), start)
                explicit = timezone_label(parsed.get("timezone"), start)
                if explicit and explicit != selected:
                    lines.append(explicit)
        except (ValueError, TypeError, KeyError):
            pass
    if not clock and not parsed.get("end_time"):
        minutes = parsed.get("duration_minutes") or payload.get("default_duration_minutes", 60)
        anchor = datetime(2000, 1, 1, tzinfo=UTC)
        lines.append(
            "продолжительность: "
            + duration_label(anchor, anchor + timedelta(minutes=minutes))
            + (" (по умолчанию)" if parsed.get("duration_minutes") is None else "")
        )
    selected = next(
        (c for c in payload.get("calendars", []) if c["id"] == parsed.get("calendar_id")), None
    )
    if selected:
        lines.append("календарь: " + selected["title"])
    recurrence = parsed.get("recurrence")
    if recurrence:
        lines.append(
            "повтор: "
            + ", ".join(WEEKDAYS[i] for i in sorted(set(recurrence["weekdays"])) if 0 <= i < 7)
        )
        if recurrence.get("until_date"):
            lines.append("по " + date_label(recurrence["until_date"]))
        elif recurrence.get("count"):
            lines.append("число встреч: " + str(recurrence["count"]))
        else:
            lines.append("без даты окончания")
    return "\n".join(lines)


def escape_clipped(text, budget):
    from html import escape

    parts = []
    used = 0
    for char in text:
        encoded = escape(char)
        if used + len(encoded) > budget - 1:
            parts.append("…")
            break
        parts.append(encoded)
        used += len(encoded)
    return "".join(parts)


def event_title(title, link=None, budget=500):
    from html import escape
    from urllib.parse import urlsplit

    label = escape_clipped(title, budget)
    if isinstance(link, str) and len(link) < 600:
        url = urlsplit(link)
        if url.scheme == "https" and url.hostname in ("www.google.com", "calendar.google.com"):
            label = f'<a href="{escape(link, quote=True)}">{label}</a>'
    return f"<b>{label}</b>"
