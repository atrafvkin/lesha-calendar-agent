"""Translate only the selected, freshly fetched event and an explicit field mask."""

import copy
from datetime import UTC, datetime, timedelta

from app.event_rules import NeedsField, resolve_draft, zone
from app.google_events import event_body

TEMPORAL = {"date", "time", "end", "duration", "timezone", "recurrence"}


def from_google(raw, previous, calendar_id, timezone):
    parsed = copy.deepcopy(previous)
    name = raw.get("start", {}).get("timeZone") or timezone
    start = datetime.fromisoformat(raw["start"]["dateTime"]).astimezone(zone(name))
    end = datetime.fromisoformat(raw["end"]["dateTime"]).astimezone(zone(name))
    parsed.update(
        summary=raw.get("summary", ""),
        date=start.date().isoformat(),
        date_precision="explicit",
        partial_date=None,
        weekday=None,
        start_time=start.strftime("%H:%M"),
        exact_start=True,
        end_time=end.strftime("%H:%M"),
        end_date=end.date().isoformat(),
        duration_minutes=int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() // 60),
        timezone=name,
        timezone_explicit=True,
        calendar_id=calendar_id,
        location=raw.get("location", ""),
        description=raw.get("description", ""),
        field_evidence=[],
        missing_fields=[],
        ambiguities=[],
        candidate_calendar_ids=[],
    )
    recurrence = raw.get("recurrence")
    if not recurrence:
        parsed.update(intent="single", recurrence=None)
    elif len(recurrence) == 1 and recurrence[0].startswith("RRULE:"):
        fields = dict(part.split("=", 1) for part in recurrence[0][6:].split(";") if "=" in part)
        days = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
        if (
            fields.get("FREQ") == "WEEKLY"
            and fields.get("INTERVAL", "1") == "1"
            and all(d in days for d in fields.get("BYDAY", "").split(","))
        ):
            until = fields.get("UNTIL")
            if until:
                ending = (
                    datetime.strptime(until, "%Y%m%dT%H%M%SZ")
                    .replace(tzinfo=UTC)
                    .astimezone(zone(name))
                    .date()
                    .isoformat()
                )
            else:
                ending = None
            parsed.update(
                intent="recurring",
                recurrence=dict(
                    frequency="weekly",
                    interval=1,
                    weekdays=[days.index(d) for d in fields["BYDAY"].split(",")],
                    start_mode="exact",
                    count=int(fields["COUNT"]) if "COUNT" in fields else None,
                    until_date=ending,
                    until_precision="explicit" if ending else "unknown",
                    exclusions=[],
                ),
            )
    return parsed


def proposal_body(request_id, base, parsed, fields, context, calendars):
    context = copy.deepcopy(context)
    # Editing an existing event is explicit; unchanged past occurrences are not new writes.
    context["received_at"] = "1970-01-01T00:00:00+00:00"
    context.pop("series_anchor", None)
    draft = resolve_draft(parsed, context, calendars)
    proposed = copy.deepcopy(base)
    body = event_body(request_id, base["id"], draft)
    patch = {}
    if set(fields) & TEMPORAL:
        patch.update(start=body["start"], end=body["end"])
        if "recurrence" in fields:
            if base.get("recurringEventId"):
                raise NeedsField("unsupported", "recurring")
            patch["recurrence"] = body.get("recurrence", [])
    for group, google_field in (
        ("summary", "summary"),
        ("location", "location"),
        ("description", "description"),
    ):
        if group in fields:
            patch[google_field] = body.get(google_field, "")
    proposed.update(patch)
    return draft, proposed, patch


def unchanged_for_move(before, after):
    """Move may change organizer/id/etag, but must not silently authorize content changes."""
    return all(
        before.get(k) == after.get(k)
        for k in (
            "summary",
            "start",
            "end",
            "location",
            "description",
            "recurrence",
            "attendees",
            "reminders",
        )
    )


def target_window(raw):
    start = datetime.fromisoformat(raw["start"]["dateTime"])
    return (start - timedelta(seconds=1)).isoformat(), (start + timedelta(seconds=1)).isoformat()
