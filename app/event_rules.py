"""Deterministic validation of untrusted parser proposals."""

import re
from datetime import UTC, date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class NeedsField(Exception):
    def __init__(self, field, reason=None):
        self.field, self.reason = field, reason or field
        super().__init__(self.reason)


def zone(value):
    if re.fullmatch(r"[+-]\d{2}:\d{2}", value):
        hours, minutes = map(int, value[1:].split(":"))
        if hours > 14 or minutes > 59 or (hours == 14 and minutes):
            raise ValueError("invalid offset")
        return timezone(timedelta(minutes=(hours * 60 + minutes) * (-1 if value[0] == "-" else 1)))
    return ZoneInfo(value)


def local_instant(day, clock, tz):
    # Round-trip each fold: zero valid instants = DST gap, two = ambiguous fold.
    naive = datetime.combine(date.fromisoformat(day), time.fromisoformat(clock))
    if naive.tzinfo or not re.fullmatch(r"\d{2}:\d{2}", clock):
        raise ValueError("expected local HH:MM")
    instants = {
        naive.replace(tzinfo=tz, fold=fold).astimezone(UTC)
        for fold in (0, 1)
        if naive.replace(tzinfo=tz, fold=fold).astimezone(UTC).astimezone(tz).replace(tzinfo=None)
        == naive
    }
    if len(instants) != 1:
        raise NeedsField("timezone", "dst")
    return instants.pop().astimezone(tz)


def unsupported_source(text):
    if re.search(r"https?://|www\.", text, re.I):
        return "unsupported"
    if re.search(
        r"\b(ежедневно|ежемесячно|ежегодно|daily|monthly|yearly|rrule)\b|кажд[а-яё]*\s+(день|месяц|год)",
        text,
        re.I,
    ):
        return "recurring"
    return None


def recurrence_hint(text):
    return bool(
        re.search(
            r"\b(кажд[а-яё]*|еженедельно|weekly|every)\b|\bпо\s+(понедельник|вторник|сред|четверг|пятниц|суббот|воскресень)",
            text,
            re.I,
        )
    )


def normalize_relative_precision(parsed, context):
    """Repair a contradictory model label only when source and arithmetic prove the date."""
    if parsed.get("date_precision") != "unknown" or not parsed.get("date"):
        return
    if context.get("source_kind") not in ("text", "voice", "forward"):
        return
    if any(
        e["field"] == "date" and e["source"] == "conflict" for e in parsed.get("field_evidence", [])
    ):
        return
    reference = context.get("parsed_reference_at", context.get("reference_at"))
    source = context.get("parsed_source_text", context.get("text", "")).casefold()
    words = [
        (word, delta)
        for word, delta in (("послезавтра", 2), ("завтра", 1), ("сегодня", 0))
        if re.search(r"\b" + word + r"\b", source)
    ]
    if not reference or len(words) != 1:
        return
    try:
        name = (
            parsed.get("timezone")
            if parsed.get("timezone_explicit")
            else context["timezone_snapshot"]
        )
        expected = datetime.fromisoformat(reference).astimezone(
            zone(name or "")
        ).date() + timedelta(days=words[0][1])
    except (ValueError, KeyError, ZoneInfoNotFoundError):
        return
    if parsed["date"] == expected.isoformat():
        parsed["date_precision"] = "relative"


def apply_current_year(parsed, context):
    """Default only a known month/day, anchored to this request, never wall-clock now."""
    if parsed.get("date_precision") != "yearless":
        return parsed
    partial = parsed.get("partial_date")
    if not partial and parsed.get("date"):
        try:
            partial = date.fromisoformat(parsed["date"]).strftime("%d.%m")
        except ValueError:
            return parsed
    if not partial or not context.get("received_at"):
        return parsed
    try:
        name = (
            parsed.get("timezone")
            if parsed.get("timezone_explicit")
            else context["timezone_snapshot"]
        )
        year = datetime.fromisoformat(context["received_at"]).astimezone(zone(name or "")).year
        day = datetime.strptime(partial + "." + str(year), "%d.%m.%Y").date()
    except (ValueError, ZoneInfoNotFoundError):
        parsed["date"] = None
        return parsed
    parsed.update(date=day.isoformat(), date_precision="explicit", partial_date=None)
    parsed["ambiguities"] = [
        a
        for a in parsed.get("ambiguities", [])
        if not ("year" in a.casefold() or "год" in a.casefold())
    ]
    return parsed


def check_field_evidence(parsed):
    for item in parsed.get("field_evidence", []):
        if item["source"] == "conflict":
            field = "time" if item["field"] == "duration" else item["field"]
            raise NeedsField(field, field)


def allowed_start(parsed):
    return bool(parsed.get("start_time")) and (
        parsed.get("exact_start")
        or any(
            item["field"] == "time"
            and item["source"] == "approximate"
            and bool(item.get("excerpt", "").strip())
            for item in parsed.get("field_evidence", [])
        )
    )


def clear_field_evidence(parsed, field):
    fields = {field} | ({"duration"} if field == "time" else set())
    parsed["field_evidence"] = [
        item for item in parsed.get("field_evidence", []) if item["field"] not in fields
    ]
    return parsed


def resolve_draft(parsed, context, calendars):
    """Returns validated instants or a concrete clarification, never a guessed date."""
    apply_current_year(parsed, context)
    if parsed["date_precision"] == "yearless" or (
        parsed.get("partial_date") and not parsed.get("date")
    ):
        raise NeedsField("date", "full_date")
    if parsed["intent"] == "recurring":
        from app.recurring import resolve_series

        try:
            return resolve_series(parsed, context, calendars)
        except OverflowError:
            raise NeedsField("date", "invalid_date") from None
    normalize_relative_precision(parsed, context)
    if parsed["intent"] != "single":
        raise NeedsField("unsupported", parsed["intent"])
    if not parsed["summary"].strip():
        raise NeedsField("summary")
    check_field_evidence(parsed)
    if not parsed["date"] or parsed["date_precision"] in ("unknown", "yearless"):
        raise NeedsField("date", "full_date")
    if (
        parsed["date_precision"] == "relative"
        and (
            context["source_kind"] == "forward"
            or context.get("parsed_origin_kind", context.get("origin_kind")) == "forward"
        )
        and not context.get("parsed_reference_at", context.get("reference_at"))
    ):
        raise NeedsField("date", "forward_date")
    try:
        day = date.fromisoformat(parsed["date"])
    except ValueError:
        raise NeedsField("date", "invalid_date") from None
    if parsed["weekday"] is not None and day.weekday() != parsed["weekday"]:
        raise NeedsField("date", "weekday")
    if parsed["date_precision"] == "relative":
        source = context.get("parsed_source_text", context.get("text", "")).casefold()
        reference = context.get("parsed_reference_at", context.get("reference_at"))
        relative_day = next(
            (
                delta
                for word, delta in (("послезавтра", 2), ("завтра", 1), ("сегодня", 0))
                if re.search(r"\b" + word + r"\b", source)
            ),
            None,
        )
        if relative_day is not None and reference:
            name = (
                parsed["timezone"] if parsed["timezone_explicit"] else context["timezone_snapshot"]
            )
            try:
                expected = datetime.fromisoformat(reference).astimezone(
                    zone(name or "")
                ).date() + timedelta(days=relative_day)
            except (ValueError, ZoneInfoNotFoundError):
                raise NeedsField("timezone") from None
            if day != expected:
                raise NeedsField("date", "ambiguity")
    if not allowed_start(parsed):
        raise NeedsField("time", "exact_time")
    tz_name = parsed["timezone"] if parsed["timezone_explicit"] else context["timezone_snapshot"]
    try:
        tz = zone(tz_name or "")
    except (ValueError, ZoneInfoNotFoundError):
        raise NeedsField("timezone") from None
    try:
        start = local_instant(parsed["date"], parsed["start_time"], tz)
        if parsed["end_time"]:
            end = local_instant(parsed["end_date"] or parsed["date"], parsed["end_time"], tz)
            duration_source = "explicit"
        else:
            duration = parsed["duration_minutes"]
            if duration is None:
                duration = context["default_duration_minutes"]
                duration_source = "default"
            else:
                duration_source = "explicit"
            if not 1 <= duration <= 1440:
                raise NeedsField("time", "duration")
            end = (start.astimezone(UTC) + timedelta(minutes=duration)).astimezone(tz)
    except ValueError:
        raise NeedsField("time", "invalid_time") from None
    if end.astimezone(UTC) <= start.astimezone(UTC):
        raise NeedsField("time", "end_before_start")
    if (end.astimezone(UTC) - start.astimezone(UTC)) > timedelta(days=7):
        raise NeedsField("time", "duration")
    if start <= datetime.fromisoformat(context["received_at"]):
        raise NeedsField("date", "past")
    if parsed["calendar_id"] not in {c["id"] for c in calendars}:
        raise NeedsField("calendar")
    return {
        "summary": parsed["summary"].strip(),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "timezone": tz_name,
        "duration_source": duration_source,
        "calendar_id": parsed["calendar_id"],
        "location": parsed["location"],
        "description": parsed["description"],
    }


MONTHS = {
    name: i
    for i, name in enumerate(
        (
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
        ),
        1,
    )
}


def conversational_date_time(parsed, field, text, reference_at=None, timezone_name="Europe/Moscow"):
    """Exact owner answers; request-year default is applied separately."""
    if field not in ("date", "time"):
        return None
    raw = text.casefold().strip().rstrip(".!?").strip()
    duration = None
    duration_match = re.search(r"\s+на\s+(\d{1,4})\s*(мин(?:ут(?:а|ы)?)?|ч(?:ас(?:а|ов)?)?)$", raw)
    if duration_match:
        duration = int(duration_match[1]) * (60 if duration_match[2].startswith("ч") else 1)
        if not 1 <= duration <= 1440:
            return None
        raw = raw[: duration_match.start()].strip()
    clock_match = re.search(r"(?:^|\s)(?:в\s+)?(\d{1,2}:\d{2})$", raw)
    clock = None
    if clock_match:
        try:
            clock = time.fromisoformat(clock_match[1].zfill(5)).strftime("%H:%M")
        except ValueError:
            return None
        raw = raw[: clock_match.start()].strip()
    if duration is not None and clock is None:
        return None
    day = None
    partial = None
    if raw in ("сегодня", "завтра", "послезавтра") and reference_at:
        try:
            answer_zone = (
                parsed.get("timezone") if parsed.get("timezone_explicit") else timezone_name
            )
            day = datetime.fromisoformat(reference_at).astimezone(zone(answer_zone or "")).date()
            day += timedelta(days=("сегодня", "завтра", "послезавтра").index(raw))
        except (ValueError, ZoneInfoNotFoundError):
            return None
    elif re.fullmatch(r"\d{4}", raw) and parsed.get("partial_date"):
        try:
            day = datetime.strptime(parsed["partial_date"] + "." + raw, "%d.%m.%Y").date()
        except ValueError:
            return None
    elif raw:
        iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", raw)
        numeric = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?", raw)
        words = re.fullmatch(
            r"(\d{1,2})\s+(" + "|".join(MONTHS) + r")(?:\s+(\d{4})(?:\s+года?)?)?", raw
        )
        if iso:
            year, month, number = map(int, iso.groups())
        elif numeric or words:
            match = numeric or words
            number = int(match[1])
            month = int(match[2]) if numeric else MONTHS[match[2]]
            year = int(match[3]) if match[3] else None
        else:
            return None
        try:
            validated = date(year if year is not None else 2000, month, number)
        except ValueError:
            return None
        if year is None:
            partial = validated.strftime("%d.%m")
        else:
            day = validated
    elif clock is None:
        return None
    p = dict(parsed)
    if day or partial:
        end = None
        if day and p.get("date") and p.get("end_date"):
            try:
                end = day + (date.fromisoformat(p["end_date"]) - date.fromisoformat(p["date"]))
            except ValueError:
                return None
        p.update(
            date=day.isoformat() if day else None,
            date_precision="explicit" if day else "yearless",
            partial_date=partial,
            weekday=None,
            end_date=end.isoformat() if end else None,
        )
        if p.get("recurrence"):
            p["recurrence"] = dict(p["recurrence"], start_mode="not_before")
    if clock:
        p.update(start_time=clock, exact_start=True)
    if duration is not None:
        p.update(duration_minutes=duration, end_time=None, end_date=None)
    p["missing_fields"] = []
    p["ambiguities"] = []
    return clear_field_evidence(p, field)


def simple_answer(
    parsed, field, text, reference_at=None, timezone_name="Europe/Moscow", year_reference_at=None
):
    """Return a copied draft for exact slots; None means a contextual GPT clarification."""
    conversational = conversational_date_time(parsed, field, text, reference_at, timezone_name)
    if conversational is not None:
        clear_field_evidence(conversational, field)
        return apply_current_year(
            conversational, {"received_at": year_reference_at, "timezone_snapshot": timezone_name}
        )
    p = dict(parsed)
    text = text.strip()
    if field == "summary" and 0 < len(text) <= 300:
        p["summary"] = text
    elif field == "time" and re.fullmatch(r"\d{1,2}:\d{2}", text):
        try:
            clock = time.fromisoformat(text.zfill(5))
        except ValueError:
            return None
        p.update(start_time=clock.strftime("%H:%M"), exact_start=True)
    elif field == "date" and re.fullmatch(r"\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4}", text):
        try:
            day = (
                datetime.strptime(text, "%d.%m.%Y").date()
                if "." in text
                else date.fromisoformat(text)
            )
        except ValueError:
            return None
        end_day = None
        if p.get("date") and p.get("end_date"):
            try:
                end_day = day + (date.fromisoformat(p["end_date"]) - date.fromisoformat(p["date"]))
            except ValueError:
                return None
        p.update(
            date=day.isoformat(),
            date_precision="explicit",
            weekday=None,
            end_date=end_day.isoformat() if end_day else None,
        )
        if p.get("recurrence"):
            p["recurrence"] = dict(p["recurrence"], start_mode="not_before")
    elif field == "end_date" and re.fullmatch(r"\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4}", text):
        try:
            day = (
                datetime.strptime(text, "%d.%m.%Y").date()
                if "." in text
                else date.fromisoformat(text)
            )
        except ValueError:
            return None
        p["end_date"] = day.isoformat()
    elif field == "series_end":
        if not p.get("recurrence"):
            return None
        r = dict(p["recurrence"])
        if text.casefold() == "без даты окончания":
            r.update(count=None, until_date=None, until_precision="unknown")
        elif re.fullmatch(r"\d+", text) and 1 <= int(text) <= 2147483647:
            r.update(count=int(text), until_date=None, until_precision="unknown")
        else:
            try:
                day = (
                    datetime.strptime(text, "%d.%m.%Y").date()
                    if "." in text
                    else date.fromisoformat(text)
                )
            except ValueError:
                return None
            r.update(count=None, until_date=day.isoformat(), until_precision="explicit")
        p["recurrence"] = r
    elif field == "series_days" and p.get("recurrence"):
        words = re.sub(r"\b(по|и|каждую|каждый|каждое)\b", " ", text.casefold())
        stems = ("понедельник", "вторник", "сред", "четверг", "пятниц", "суббот", "воскресень")
        parts = [v for v in re.split(r"[\s,;]+", words) if v]
        days = []
        for part in parts:
            found = next((i for i, stem in enumerate(stems) if part.startswith(stem)), None)
            if found is None:
                return None
            days.append(found)
        if not days:
            return None
        p["recurrence"] = dict(p["recurrence"], weekdays=sorted(set(days)))
    elif field == "timezone":
        offset_text = text.casefold()
        if offset_text.startswith("(") and offset_text.endswith(")"):
            offset_text = offset_text[1:-1].strip()
        offset = re.fullmatch(r"utc([+-])(\d{1,2})(?::(\d{2}))?", offset_text)
        if offset:
            text = f"{offset[1]}{int(offset[2]):02d}:{int(offset[3] or 0):02d}"
        try:
            zone(text)
        except (ValueError, ZoneInfoNotFoundError):
            return None
        p.update(timezone=text, timezone_explicit=True)
    else:
        return None
    p["missing_fields"] = []
    p["ambiguities"] = []
    return clear_field_evidence(p, field)


def busy_interval(event, calendar_zone):
    from app.task_blocks import is_task_block

    if is_task_block(event):
        return None
    if event.get("status") == "cancelled" or event.get("transparency") == "transparent":
        return None
    if any(
        a.get("self") and a.get("responseStatus") == "declined" for a in event.get("attendees", [])
    ):
        return None
    try:
        result = []
        for key in ("start", "end"):
            part = event[key]
            if "dateTime" in part:
                value = datetime.fromisoformat(part["dateTime"].replace("Z", "+00:00"))
                if value.tzinfo is None:
                    value = value.replace(tzinfo=zone(part.get("timeZone", calendar_zone)))
            else:
                value = datetime.combine(
                    date.fromisoformat(part["date"]), time(), zone(calendar_zone)
                )
            result.append(value.astimezone(UTC))
        if result[1] <= result[0]:
            raise ValueError("invalid event interval")
        return tuple(result)
    except (KeyError, ValueError, ZoneInfoNotFoundError):
        # A malformed busy event is not evidence of availability.
        raise NeedsField("check", "invalid_google_event") from None


def overlaps(a, b):
    return a[0] < b[1] and b[0] < a[1]
