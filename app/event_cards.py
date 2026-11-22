from datetime import datetime
from html import escape

from app.display import date_label, duration_label, event_title, interval_label, known_details
from app.event_rules import zone
from app.telegram_ui import TEXT, button


def callback(request, action):
    return f"e:{request.id}:{request.revision}:{action}"


def transcript_pages(payload):
    pages = []
    for i, voice in enumerate(payload.get("voices", []), 1):
        text = voice.get("transcript")
        if text:
            for offset in range(0, len(text), 500):
                pages.append(
                    TEXT["events"]["transcript_item"].format(
                        number=i, text=text[offset : offset + 500]
                    )
                )
    return pages


def checked_period(draft):
    tz = zone(draft["timezone"])
    start, end = (
        date_label(datetime.fromisoformat(draft[k]).astimezone(tz).date())
        for k in ("checked_from", "checked_until")
    )
    template = "series_window" if draft["has_unchecked"] else "series_all_checked"
    return TEXT["events"][template].format(start=start, end=end, count=draft["checked_count"])


def card(request, payload):
    t = TEXT["events"]
    rows = []
    status = request.status
    parsed = payload.get("parsed") or {}
    heading = parsed.get("summary") or "📝 новый слот"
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
            "text": "<b>"
            + escape(heading)
            + "</b>\n\n"
            + escape(t["transcript_page"].format(page=page + 1, pages=len(transcripts)))
            + "\n"
            + escape(transcripts[page]),
            "parse_mode": "HTML",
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
        body = t["answer_next"] + "\n❓ " + body
        if field == "calendar":
            rows += [
                [button(c["title"][:60], callback(request, f"cal.{c['id']}"))]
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
            item["start"] = date_label(start.date()) + " " + start.strftime("%H:%M")
            item["end"] = (
                end.strftime("%H:%M")
                if start.date() == end.date()
                else date_label(end.date()) + " " + end.strftime("%H:%M")
            )
            lines.append(t["conflict_item"].format(**item))
            if c.get("occurrence"):
                lines.append(
                    t["series_occurrence"].format(
                        value=date_label(
                            datetime.fromisoformat(c["occurrence"]).astimezone(tz).date()
                        )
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
        question = (
            "series_conflict_question"
            if payload["resolved"].get("recurrence")
            else "conflict_question"
        )
        body += "\n\n❓ " + t[question]
    elif status in ("edit_scope", "delete_scope"):
        body = t[status]
        rows.append(
            [
                button(t["scope_one"], callback(request, "scope.one")),
                button(t["scope_all"], callback(request, "scope.all")),
            ]
        )
    elif status == "edit_proposal":
        from app.mutation_display import changes

        body = t["edit_proposal"] + "\n\n" + changes(payload) + "\n\n❓ сохранить эти изменения?"
        rows.append([button(t["save_edit"], callback(request, "save_edit"))])
    elif status in ("mutation_unknown", "mutation_error", "edit_conflict"):
        body = t[status]
        if payload.get("mutation_error") == "moved_external_change":
            body = (
                "слот уже перенесён в выбранный календарь, но затем изменился. "
                "остальные правки не записаны. загрузите актуальную версию."
            )
        action = "mutation_retry" if status == "mutation_unknown" else "reload_edit"
        rows.append([button(t[action], callback(request, action))])
    elif status == "deleted":
        return {
            "text": t["deleted"],
            "reply_markup": {"inline_keyboard": [[button(TEXT["labels"]["menu"], "menu")]]},
        }
    elif status == "ready":
        ready = payload.get("ready", {})
        deadline = ready.get("deadline") or ready.get("shown_deadline")
        time_label = (
            datetime.fromisoformat(deadline)
            .astimezone(zone(payload["timezone_snapshot"]))
            .strftime("%H:%M")
            if deadline
            else "после доставки карточки"
        )
        body = t["ready_deadline"].format(time=time_label)
        rows.append([button(t["add_now"], callback(request, "add_now"))])
        rows.append([button(t["edit"], callback(request, "edit"))])
    elif status == "succeeded":
        if transcripts:
            rows.append([button(t["transcript_show"], callback(request, "transcript.0"))])
        if payload.get("flow_version") == 2:
            rows.insert(
                0,
                [
                    button(t["leave"], callback(request, "leave")),
                    button(t["edit"], callback(request, "edit_created")),
                    button(t["delete"], callback(request, "delete_created")),
                ],
            )
        rows.append([button(TEXT["labels"]["menu"], "menu")])
        rendered = success_card(request, payload, rows)
        if payload.get("flow_version") == 2:
            rendered["text"] = (
                escape(payload.get("result_heading") or t["created"]) + "\n\n" + rendered["text"]
            )
        return rendered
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
    if parsed and status in (
        "awaiting",
        "ready",
        "checking",
        "waiting_write",
        "conflict",
        "writing",
        "uncertain",
        "error",
    ):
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
        if payload.get("edit_mode") != "created":
            rows.append([button(t["cancel"], callback(request, "cancel"))])
    if payload.get("edit_mode") == "created" and status not in (
        "mutating",
        "mutation_unknown",
        "succeeded",
        "deleted",
    ):
        rows.append([button(t["cancel_edit"], callback(request, "cancel_edit"))])
    if payload.get("flow_version") == 2 and status in ("awaiting", "conflict", "error"):
        rows.append(
            [
                button(t["resume"], callback(request, "resume")),
                button(t["new"], callback(request, "new")),
            ]
        )
    if transcripts:
        rows.append([button(t["transcript_show"], callback(request, "transcript.0"))])
    rows.append([button(TEXT["labels"]["menu"], "menu")])
    suffix = t["test_mode"] if payload.get("write_mode") == "test" else ""
    from app.display import escape_clipped

    text = "<b>" + escape_clipped(heading, 500) + "</b>\n"
    if "❓ " in body:
        before, question = body.rsplit("❓ ", 1)
        text += (
            escape_clipped(suffix + before, 2700)
            + "<b>❓ "
            + escape_clipped(question, 500)
            + "</b>"
        )
    else:
        text += escape_clipped(suffix + body, 3200)
    for label in ("дата", "время", "продолжительность", "календарь", "повтор"):
        text = text.replace("\n" + label + ":", "\n<b>" + label + ":</b>")
    return {
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": rows},
    }


def success_card(request, payload, rows):
    from html import escape

    t = TEXT["events"]["receipt"]
    d = payload["resolved"]
    tz = zone(d["timezone"])
    start, end = [datetime.fromisoformat(d[k]).astimezone(tz) for k in ("start", "end")]
    title = event_title(
        d["summary"].removeprefix("[тест] "), payload.get("result", {}).get("htmlLink")
    )
    time_range = interval_label(start, end)
    lines = [title, ""]
    recurring = d.get("recurrence")
    if recurring:
        parsed = payload["parsed"]["recurrence"]
        days = ", ".join(TEXT["events"]["weekdays"][i] for i in sorted(set(parsed["weekdays"])))
        lines.append(f"<b>{t['repeat']}:</b> {escape(days)}")
    else:
        lines.append(f"<b>{t['date']}:</b> {date_label(start.date())}")
    lines += [
        f"<b>{t['time']}:</b> {time_range}",
        f"<b>{t['duration']}:</b> {duration_label(start, end)}",
    ]
    if recurring:
        lines.append(f"<b>{t['first']}:</b> {date_label(start.date())}")
        # Finite series checked in full have their actual last local occurrence saved.
        until = parsed.get("until_date")
        if until:
            ending = date_label(datetime.fromisoformat(until).date())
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
                ending = date_label(last) + t["count"].format(count=count)
            except OverflowError:
                ending = t["after_count"].format(count=count)
        else:
            ending = t["infinite"]
        lines.append(f"<b>{t['ending']}:</b> {ending}")
    lines.append(f"<b>{t['calendar']}:</b> {escape(payload['calendar_title'])}")
    if not payload.get("parsed", {}).get("exact_start", True):
        lines.append("время ориентировочное")
    from app.time_display import timezone_label

    if payload.get("parsed", {}).get("timezone_explicit"):
        offset = timezone_label(d["timezone"], start)
        if offset != timezone_label(payload.get("timezone_snapshot"), start):
            lines.append(offset or "")
    if recurring and d.get("has_unchecked"):
        lines += ["", t["window"]]
    return {
        "text": "\n".join(lines),
        "reply_markup": {"inline_keyboard": rows},
        "parse_mode": "HTML",
    }
