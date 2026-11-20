"""Bounded weekly recurrence; model fields are proposals, never executable RRULEs."""

import re
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.event_rules import NeedsField, local_instant

DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
HORIZON_DAYS = 90


def series_instant(day, clock, tz):
    try:
        return local_instant(day, clock, tz)
    except NeedsField:
        raise NeedsField("time", "series_dst") from None
    except ValueError:
        raise NeedsField("time", "invalid_time") from None


def source_date(value, precision, context, field="date"):
    if not value or precision in ("unknown", "yearless"):
        raise NeedsField(field, "series_end" if field == "series_end" else "full_date")
    if precision == "relative" and not context.get(
        "parsed_reference_at", context.get("reference_at")
    ):
        raise NeedsField(field, "forward_date")
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise NeedsField(field, "invalid_date") from None


def resolve_series(parsed, context, calendars):
    """Pin first local date in context; caller persists it even when clarification follows."""
    from app.event_rules import resolve_draft

    r = parsed.get("recurrence")
    if not r or r["frequency"] != "weekly" or r["interval"] != 1 or r["exclusions"]:
        raise NeedsField("unsupported", "recurring")
    weekdays = sorted(set(r["weekdays"]))
    if not weekdays or any(type(d) is not int or not 0 <= d <= 6 for d in weekdays):
        raise NeedsField("series_days")
    if r["count"] is not None and (
        type(r["count"]) is not int or not 1 <= r["count"] <= 2147483647
    ):
        raise NeedsField("series_end")
    if not parsed["start_time"] or not parsed["exact_start"]:
        raise NeedsField("time", "exact_time")
    name = parsed["timezone"] if parsed["timezone_explicit"] else context["timezone_snapshot"]
    try:
        tz = ZoneInfo(name or "")
    except (ValueError, ZoneInfoNotFoundError):
        raise NeedsField("timezone", "series_zone") from None
    if any("zone" in a for a in parsed.get("ambiguities", [])):
        raise NeedsField("timezone", "series_zone")
    if any("calendar" not in a for a in parsed.get("ambiguities", [])):
        raise NeedsField("date", "ambiguity")
    until = (
        source_date(r["until_date"], r["until_precision"], context, "series_end")
        if r["until_date"] is not None
        else None
    )
    fingerprint = [weekdays, r["start_mode"], parsed["date"], parsed["date_precision"], name]
    anchor = context.get("series_anchor")
    if anchor and anchor["fingerprint"] == fingerprint:
        first = date.fromisoformat(anchor["date"])
    else:
        if r["start_mode"] == "nearest":
            if parsed["date"]:
                raise NeedsField("date", "ambiguity")
            if not context.get("reference_at"):
                raise NeedsField("date", "forward_date")
            reference = datetime.fromisoformat(context["reference_at"]).astimezone(tz)
            first = reference.date()
            for offset in range(8):
                candidate = first + timedelta(days=offset)
                if candidate.weekday() in weekdays:
                    instant = series_instant(candidate.isoformat(), parsed["start_time"], tz)
                    if instant.astimezone(UTC) > reference.astimezone(UTC):
                        first = candidate
                        break
        else:
            first = source_date(parsed["date"], parsed["date_precision"], context)
            if parsed["date_precision"] == "relative":
                text = context.get("parsed_source_text", context.get("text", "")).casefold()
                reference = datetime.fromisoformat(
                    context.get("parsed_reference_at", context["reference_at"])
                ).astimezone(tz)
                delta = next(
                    (
                        d
                        for word, d in (("послезавтра", 2), ("завтра", 1), ("сегодня", 0))
                        if re.search(r"\b" + word + r"\b", text)
                    ),
                    None,
                )
                if delta is not None and first != reference.date() + timedelta(days=delta):
                    raise NeedsField("date", "ambiguity")
            if r["start_mode"] == "exact":
                if first.weekday() not in weekdays or (
                    parsed["weekday"] is not None and first.weekday() != parsed["weekday"]
                ):
                    raise NeedsField("date", "series_first")
            else:
                first += timedelta(days=min((d - first.weekday()) % 7 for d in weekdays))
        context["series_anchor"] = {"date": first.isoformat(), "fingerprint": fingerprint}
    if until and until < first:
        raise NeedsField("series_end", "series_empty")
    if until and r["count"] is not None:
        weeks, remainder = divmod((until - first).days + 1, 7)
        total = weeks * len(weekdays) + sum(
            (first.weekday() + i) % 7 in weekdays for i in range(remainder)
        )
        if total != r["count"]:
            raise NeedsField("series_end", "series_limits")
    p = dict(
        parsed,
        intent="single",
        recurrence=None,
        date=first.isoformat(),
        date_precision="explicit",
        weekday=None,
        ambiguities=[],
    )
    if parsed.get("end_date"):
        if not parsed.get("date"):
            raise NeedsField("time", "duration")
        try:
            delta = date.fromisoformat(parsed["end_date"]) - date.fromisoformat(parsed["date"])
            p["end_date"] = (first + delta).isoformat()
        except ValueError:
            raise NeedsField("time", "duration") from None
    # Validate the occurrence before calendar selection so its first date is already pinned.
    fake_calendar = [{"id": parsed["calendar_id"]}]
    try:
        draft = resolve_draft(p, context, fake_calendar)
    except NeedsField as exc:
        if exc.reason == "dst":
            raise NeedsField("time", "series_dst") from None
        raise
    start = datetime.fromisoformat(draft["start"]).astimezone(tz)
    end = datetime.fromisoformat(draft["end"]).astimezone(tz)
    duration = end.astimezone(UTC) - start.astimezone(UTC)
    if not timedelta(0) < duration <= timedelta(days=7):
        raise NeedsField("time", "duration")
    wall_duration = end.replace(tzinfo=None) - start.replace(tzinfo=None)
    if wall_duration != duration:
        raise NeedsField("time", "series_dst")
    horizon = series_instant(
        (first + timedelta(days=HORIZON_DAYS)).isoformat(), parsed["start_time"], tz
    )
    intervals = []
    for offset in range(HORIZON_DAYS):
        day = first + timedelta(days=offset)
        if until and day > until:
            break
        if day.weekday() not in weekdays:
            continue
        if r["count"] is not None and len(intervals) >= r["count"]:
            break
        try:
            a = local_instant(day.isoformat(), parsed["start_time"], tz)
            local_end = a.replace(tzinfo=None) + wall_duration
            b = local_instant(local_end.date().isoformat(), local_end.strftime("%H:%M"), tz)
        except NeedsField:
            raise NeedsField("time", "series_dst") from None
        if b.astimezone(UTC) - a.astimezone(UTC) != duration:
            raise NeedsField("time", "series_dst")
        intervals.append({"start": a.isoformat(), "end": b.isoformat()})
    if not intervals:
        raise NeedsField("series_end", "series_empty")
    last_day = datetime.fromisoformat(intervals[-1]["start"]).astimezone(tz).date()
    next_day = last_day + timedelta(
        days=min((d - last_day.weekday() - 1) % 7 + 1 for d in weekdays)
    )
    more = not (
        (r["count"] is not None and len(intervals) == r["count"]) or (until and next_day > until)
    )
    rule = "RRULE:FREQ=WEEKLY;BYDAY=" + ",".join(DAYS[d] for d in weekdays)
    if r["count"] is not None:
        rule += ";COUNT=" + str(r["count"])
    elif until:
        # Last included occurrence, not midnight at the start of the inclusive end date.
        last_allowed = until - timedelta(days=min((until.weekday() - d) % 7 for d in weekdays))
        try:
            until_start = local_instant(last_allowed.isoformat(), parsed["start_time"], tz)
        except NeedsField:
            raise NeedsField("time", "series_dst") from None
        rule += ";UNTIL=" + until_start.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    draft.update(
        recurrence=[rule],
        weekdays=weekdays,
        series_until=r["until_date"],
        series_count=r["count"],
        intervals=intervals,
        checked_from=start.isoformat(),
        horizon_until=horizon.isoformat(),
        checked_until=horizon.isoformat() if more else intervals[-1]["end"],
        checked_until_exclusive=bool(more),
        checked_count=len(intervals),
        has_unchecked=bool(more),
        busy_until=max(
            (i["end"] for i in intervals), key=lambda v: datetime.fromisoformat(v).astimezone(UTC)
        ),
    )
    if parsed["calendar_id"] not in {c["id"] for c in calendars}:
        raise NeedsField("calendar")
    return draft


def normalized_recurrence(lines):
    """Compare exactly the supported semantic rule, allowing Google's ordering/defaults."""
    if not lines:
        return None
    if len(lines) != 1 or not lines[0].upper().startswith("RRULE:"):
        raise ValueError("unsupported recurrence")
    parts = {}
    for segment in lines[0][6:].upper().split(";"):
        key, value = segment.split("=", 1)
        if key in parts or not value:
            raise ValueError("duplicate or empty component")
        parts[key] = value
    if set(parts) - {"FREQ", "BYDAY", "INTERVAL", "WKST", "COUNT", "UNTIL"}:
        raise ValueError("unexpected recurrence component")
    if parts.get("FREQ") != "WEEKLY" or int(parts.get("INTERVAL", 1)) != 1:
        raise ValueError("unexpected frequency")
    if parts.get("WKST", "MO") != "MO":
        raise ValueError("unexpected week start")
    days = tuple(sorted(set(parts.get("BYDAY", "").split(","))))
    if not days or set(days) - set(DAYS):
        raise ValueError("unexpected weekdays")
    if "COUNT" in parts and "UNTIL" in parts:
        raise ValueError("two limits")
    count = int(parts["COUNT"]) if "COUNT" in parts else None
    if count is not None and not 1 <= count <= 2147483647:
        raise ValueError("invalid count")
    until = (
        datetime.strptime(parts["UNTIL"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        if "UNTIL" in parts
        else None
    )
    return days, count, until
