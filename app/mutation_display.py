"""Compact escaped by the shared card renderer; values come from the fetched event."""

from datetime import datetime

from app.display import date_label, interval_label
from app.event_rules import zone


def changes(data):
    edit = data["edit"]
    before, after = edit["base"], edit["proposed"]
    lines = []
    labels = dict(summary="название", location="место", description="описание", recurrence="повтор")
    for key, label in labels.items():
        if before.get(key) != after.get(key):
            a, b = before.get(key) or "не указано", after.get(key) or "не указано"
            if key == "recurrence":
                a = "серия" if before.get(key) else "одна встреча"
                b = "серия по новым правилам" if after.get(key) else "одна встреча"
            from app.sync_display import difference_excerpt

            a, b = difference_excerpt(str(a), str(b))
            lines.append(f"{label}: {a} → {b}")
    if any(before.get(k) != after.get(k) for k in ("start", "end")):

        def label(value):
            a, b = (
                datetime.fromisoformat(value[k]["dateTime"]).astimezone(
                    zone(data["timezone_snapshot"])
                )
                for k in ("start", "end")
            )
            return date_label(a.date()) + ", " + interval_label(a, b)

        lines.append("время: " + label(before) + " → " + label(after))
    if edit["target"]["google_id"] != edit["destination"]:
        lines.append(
            "календарь: " + data.get("calendar_title", "прежний") + " → " + edit["calendar_title"]
        )
    return "\n".join(lines) or "значения не изменились"
