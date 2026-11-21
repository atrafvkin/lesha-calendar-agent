from datetime import datetime

from app.event_rules import zone
from app.telegram_ui import TEXT, button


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


def known_details(parsed, payload):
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
    values["timezone"] = (
        parsed.get("timezone")
        if parsed.get("timezone_explicit")
        else payload.get("timezone_snapshot")
    )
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
        datetime.fromisoformat(draft[k]).astimezone(tz).strftime("%d.%m.%Y %H:%M %z")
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
    if status == "awaiting":
        field = request.awaiting_field
        body = t["questions"].get(
            payload.get("reason"), t["questions"].get(field, t["questions"]["date"])
        )
        if field == "date" and parsed.get("partial_date"):
            body = t["questions"]["year"]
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
            for field in ("start", "end"):
                item[field] = (
                    datetime.fromisoformat(c[field]).astimezone(tz).strftime("%d.%m.%Y %H:%M %z")
                )
            lines.append(t["conflict_item"].format(**item))
            if c.get("occurrence"):
                lines.append(
                    t["series_occurrence"].format(
                        value=datetime.fromisoformat(c["occurrence"])
                        .astimezone(tz)
                        .strftime("%d.%m.%Y %H:%M %z")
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
        d = payload["resolved"]
        start, end = datetime.fromisoformat(d["start"]), datetime.fromisoformat(d["end"])
        body = t["success"].format(
            date=start.strftime("%d.%m.%Y"),
            start=start.strftime("%H:%M"),
            end=end.strftime("%d.%m.%Y %H:%M"),
            timezone=d["timezone"],
            calendar=payload["calendar_title"],
            link=payload["result"]["htmlLink"],
        )
        if d.get("recurrence"):
            body = t["series_success"] + "\n" + known_details(parsed, payload)
            body += "\n\n" + checked_period(d) + "\n" + payload["result"]["htmlLink"]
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
        details = known_details(parsed, payload)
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
