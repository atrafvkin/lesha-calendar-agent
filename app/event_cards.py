from datetime import datetime

from app.event_rules import zone
from app.telegram_ui import TEXT, button
from app.time_display import timezone_label


def callback(request, action):
    return f"e:{request.id}:{request.revision}:{action}"


def transcript_pages(payload):
    pages = []
    for i, voice in enumerate(payload.get("voices", []), 1):
        text = voice.get("transcript")
        if text:
            for offset in range(0, len(text), 2800):
                pages.append(
                    TEXT["events"]["transcript_item"].format(
                        number=i, text=text[offset : offset + 2800]
                    )
                )
    return pages


def known_details(parsed, payload, show_timezone=True):
    t = TEXT["events"]["known"]
    values = {"date": parsed.get("date") or parsed.get("partial_date")}
    if parsed.get("exact_start"):
        values["start"] = parsed.get("start_time")
    if parsed.get("end_time"):
        values["end"] = " ".join(v for v in (parsed.get("end_date"), parsed["end_time"]) if v)
    else:
        values["duration"] = parsed.get("duration_minutes") or payload.get(
            "default_duration_minutes"
        )
    if show_timezone:
        name = (
            parsed.get("timezone")
            if parsed.get("timezone_explicit")
            else payload.get("timezone_snapshot")
        )
        reference = payload.get("resolved", {}).get("start") or payload.get("received_at")
        if parsed.get("date"):
            reference = parsed["date"] + "T" + (parsed.get("start_time") or "12:00")
        values["timezone"] = timezone_label(name, reference)
    selected = next(
        (c for c in payload.get("calendars", []) if c["id"] == parsed.get("calendar_id")),
        None,
    )
    if selected:
        values["calendar"] = selected["title"]
    recurrence = parsed.get("recurrence")
    if recurrence:
        labels = TEXT["events"]["weekdays"]
        values["days"] = ", ".join(
            labels[i] for i in sorted(set(recurrence["weekdays"])) if 0 <= i < 7
        )
        anchor = payload.get("series_anchor")
        if anchor:
            values.pop("date", None)
            values["first_date"] = anchor["date"]
        if recurrence["count"] is not None:
            values["count"] = recurrence["count"]
        if recurrence["until_date"]:
            values["until"] = recurrence["until_date"]
    lines = [t[k].format(value=v) for k, v in values.items() if v is not None]
    if (
        recurrence
        and recurrence["count"] is None
        and not recurrence["until_date"]
        and "until_date" not in payload.get("visual_dates", {}).get("unresolved_dates", [])
    ):
        lines.append(TEXT["events"]["series_infinite"])
    return "\n".join(lines)


def checked_period(draft):
    tz = zone(draft["timezone"])
    start, end = (
        datetime.fromisoformat(draft[k]).astimezone(tz).strftime("%d.%m.%Y %H:%M")
        for k in ("checked_from", "checked_until")
    )
    template = "series_window" if draft["has_unchecked"] else "series_all_checked"
    return TEXT["events"][template].format(start=start, end=end, count=draft["checked_count"])


def card(request, payload):
    t = TEXT["events"]
    rows = []
    status = request.status
    parsed = payload.get("parsed") or {}
    heading = t["heading"].format(summary=parsed.get("summary") or t["untitled"])
    transcripts = transcript_pages(payload)
    if "transcript_page" in payload and transcripts:
        page = min(payload["transcript_page"], len(transcripts) - 1)
        navigation = []
        if page:
            navigation.append(
                button(t["transcript_prev"], callback(request, f"transcript.{page - 1}"))
            )
        if page + 1 < len(transcripts):
            navigation.append(
                button(t["transcript_next"], callback(request, f"transcript.{page + 1}"))
            )
        return {
            "text": heading
            + "\n\n"
            + t["transcript_page"].format(page=page + 1, pages=len(transcripts))
            + "\n"
            + transcripts[page],
            "reply_markup": {
                "inline_keyboard": ([navigation] if navigation else [])
                + [[button(t["transcript_back"], callback(request, "transcript_back"))]]
            },
        }
    if status == "document_select":
        body = t["document_choose"]
        for i, item in enumerate(payload["document"]["candidates"]):
            value = item["parsed"]
            body += (
                "\n\n"
                + str(i + 1)
                + ". "
                + value["summary"][:180]
                + "\n"
                + known_details(value, payload, show_timezone=False)
            )
            rows.append(
                [button(str(i + 1) + ". " + value["summary"][:45], callback(request, f"doc.{i}"))]
            )
    elif status == "awaiting":
        field = request.awaiting_field
        body = t["questions"].get(
            payload.get("reason"), t["questions"].get(field, t["questions"]["date"])
        )
        body += "\n" + t["answer_next"]
        if field == "calendar":
            rows += [
                [button(f"{c['title'][:45]} · #{c['id']}", callback(request, f"cal.{c['id']}"))]
                for c in payload.get("calendars", [])
            ]
    elif status == "conflict":
        lines = []
        conflicts = payload.get("conflicts", [])
        pages = max(1, (len(conflicts) + 3) // 4)
        page = min(payload.get("conflict_page", 0), pages - 1)
        for c in conflicts[page * 4 : (page + 1) * 4]:
            item = dict(c)
            item["title"] = item.get("title") or t["busy_untitled"]
            tz = zone(payload["resolved"]["timezone"])
            start, end = [
                datetime.fromisoformat(c[field]).astimezone(tz) for field in ("start", "end")
            ]
            item["start"] = start.strftime("%d.%m.%Y %H:%M")
            item["end"] = end.strftime("%H:%M" if start.date() == end.date() else "%d.%m.%Y %H:%M")
            lines.append(t["conflict_item"].format(**item))
            if c.get("occurrence"):
                lines.append(
                    t["series_occurrence"].format(
                        value=datetime.fromisoformat(c["occurrence"])
                        .astimezone(tz)
                        .strftime("%d.%m.%Y %H:%M")
                    )
                )
        template = "series_conflict" if payload["resolved"].get("recurrence") else "conflict"
        body = t[template].format(conflicts="\n".join(lines))
        if pages > 1:
            body += t["conflict_pages"].format(count=len(conflicts), page=page + 1, pages=pages)
            navigation = []
            if page:
                navigation.append(button(t["details_prev"], callback(request, f"page.{page - 1}")))
            if page + 1 < pages:
                navigation.append(button(t["details_next"], callback(request, f"page.{page + 1}")))
            rows.append(navigation)
        if payload["resolved"].get("recurrence"):
            body += "\n\n" + checked_period(payload["resolved"])
        rows.append([button(t["anyway"], callback(request, "anyway"))])
        if payload.get("write_started"):
            body += t["recovering_conflict"]
        else:
            rows.append([button(t["change_time"], callback(request, "time"))])
    elif status == "succeeded":
        if transcripts:
            rows.append([button(t["transcript_show"], callback(request, "transcript.0"))])
        rows.append([button(TEXT["labels"]["menu"], "menu")])
        return success_card(request, payload, rows)
    elif status == "cancelled":
        return {
            "text": t["receipt"]["cancelled"],
            "reply_markup": {"inline_keyboard": [[button(TEXT["labels"]["menu"], "menu")]]},
        }
    elif status == "error":
        body = t["errors"].get(payload.get("error"), t["errors"]["generic"])
        if payload.get("retryable"):
            rows.append([button(t["retry"], callback(request, "retry"))])
    elif status == "uncertain":
        body = t["uncertain"]
        rows.append([button(t["reconcile"], callback(request, "reconcile"))])
    else:
        body = t.get(status, t["parsing"])
    if parsed and status in ("awaiting", "checking", "conflict", "writing", "uncertain", "error"):
        details = known_details(parsed, payload, show_timezone=status != "conflict")
        if details:
            body = details + "\n\n" + body
    if status not in (
        "succeeded",
        "cancelled",
        "unsupported",
        "writing",
        "uncertain",
    ) and not payload.get("write_started"):
        rows.append([button(t["cancel"], callback(request, "cancel"))])
    if transcripts:
        rows.append([button(t["transcript_show"], callback(request, "transcript.0"))])
    rows.append([button(TEXT["labels"]["menu"], "menu")])
    suffix = t["test_mode"] if payload.get("write_mode") == "test" else ""
    return {
        "text": (heading + "\n" + body + suffix)[:4000],
        "reply_markup": {"inline_keyboard": rows},
    }


def plural(number, one, few, many):
    return (
        one
        if number % 10 == 1 and number % 100 != 11
        else few
        if 2 <= number % 10 <= 4 and not 12 <= number % 100 <= 14
        else many
    )


def duration_label(start, end):
    from datetime import UTC

    minutes = int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() // 60)
    hours, minutes = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append(f"{hours} {plural(hours, *TEXT['events']['receipt']['hours'])}")
    if minutes or not parts:
        parts.append(f"{minutes} {plural(minutes, *TEXT['events']['receipt']['minutes'])}")
    return " ".join(parts)


def success_card(request, payload, rows):
    from html import escape
    from urllib.parse import urlsplit

    t = TEXT["events"]["receipt"]
    d = payload["resolved"]
    tz = zone(d["timezone"])
    start, end = [datetime.fromisoformat(d[k]).astimezone(tz) for k in ("start", "end")]
    title = escape(d["summary"].removeprefix("[тест] "))
    link = payload.get("result", {}).get("htmlLink")
    if (
        isinstance(link, str)
        and urlsplit(link).scheme == "https"
        and urlsplit(link).hostname in ("www.google.com", "calendar.google.com")
    ):
        title = f'<a href="{escape(link, quote=True)}">{title}</a>'
    time_range = start.strftime("%H:%M") + "–" + end.strftime("%H:%M")
    if start.date() != end.date():
        time_range += t["overnight"].format(date=end.strftime("%d.%m.%Y"))
    lines = [f"<b>{title}</b>", ""]
    recurring = d.get("recurrence")
    if recurring:
        parsed = payload["parsed"]["recurrence"]
        days = ", ".join(TEXT["events"]["weekdays"][i] for i in sorted(set(parsed["weekdays"])))
        lines.append(f"<b>{t['repeat']}:</b> {escape(days)}")
    else:
        lines.append(f"<b>{t['date']}:</b> {start:%d.%m.%Y}")
    lines += [
        f"<b>{t['time']}:</b> {time_range}",
        f"<b>{t['duration']}:</b> {duration_label(start, end)}",
    ]
    if recurring:
        lines.append(f"<b>{t['first']}:</b> {start:%d.%m.%Y}")
        # Finite series checked in full have their actual last local occurrence saved.
        until = parsed.get("until_date")
        if until:
            ending = datetime.fromisoformat(until).strftime("%d.%m.%Y")
        elif parsed.get("count"):
            from datetime import timedelta

            count = parsed["count"]
            days = sorted(set(parsed["weekdays"]))
            try:
                full_weeks, remainder = divmod(count - 1, len(days))
                last = start.date() + timedelta(weeks=full_weeks)
                for _ in range(remainder):
                    last += timedelta(days=1)
                    while last.weekday() not in days:
                        last += timedelta(days=1)
                ending = last.strftime("%d.%m.%Y") + t["count"].format(count=count)
            except OverflowError:
                ending = t["after_count"].format(count=count)
        else:
            ending = t["infinite"]
        lines.append(f"<b>{t['ending']}:</b> {ending}")
    lines.append(f"<b>{t['calendar']}:</b> {escape(payload['calendar_title'])}")
    if recurring and d.get("has_unchecked"):
        lines += ["", t["window"]]
    return {
        "text": "\n".join(lines),
        "reply_markup": {"inline_keyboard": rows},
        "parse_mode": "HTML",
    }
