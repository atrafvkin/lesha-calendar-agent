from datetime import datetime

from app.event_rules import zone
from app.telegram_ui import TEXT, button


def callback(request, action):
    return f"e:{request.id}:{request.revision}:{action}"


def card(request, payload):
    t = TEXT["events"]
    rows = []
    status = request.status
    parsed = payload.get("parsed") or {}
    heading = t["heading"].format(summary=parsed.get("summary") or t["untitled"])
    if status == "awaiting":
        field = request.awaiting_field
        body = t["questions"].get(
            payload.get("reason"), t["questions"].get(field, t["questions"]["date"])
        )
        if field == "calendar":
            rows += [
                [button(f"{c['title'][:45]} · #{c['id']}", callback(request, f"cal.{c['id']}"))]
                for c in payload.get("calendars", [])
            ]
    elif status == "conflict":
        lines = []
        for c in payload.get("conflicts", [])[:8]:
            item = dict(c)
            tz = zone(payload["resolved"]["timezone"])
            for field in ("start", "end"):
                item[field] = (
                    datetime.fromisoformat(c[field]).astimezone(tz).strftime("%d.%m.%Y %H:%M %z")
                )
            lines.append(t["conflict_item"].format(**item))
        body = t["conflict"].format(conflicts="\n".join(lines))
        if len(payload.get("conflicts", [])) > 8:
            body += t["more_conflicts"]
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
    elif status == "error":
        body = t["errors"].get(payload.get("error"), t["errors"]["generic"])
        if payload.get("retryable"):
            rows.append([button(t["retry"], callback(request, "retry"))])
    elif status == "uncertain":
        body = t["uncertain"]
        rows.append([button(t["reconcile"], callback(request, "reconcile"))])
    else:
        body = t.get(status, t["parsing"])
    if status not in (
        "succeeded",
        "cancelled",
        "unsupported",
        "writing",
        "uncertain",
    ) and not payload.get("write_started"):
        rows.append([button(t["cancel"], callback(request, "cancel"))])
    rows.append([button(TEXT["labels"]["menu"], "menu")])
    suffix = t["test_mode"] if payload.get("write_mode") == "test" else ""
    return {
        "text": (heading + "\n" + body + suffix)[:4000],
        "reply_markup": {"inline_keyboard": rows},
    }
