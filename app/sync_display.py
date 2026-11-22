"""Human labels for Calendar recurrence changes, never expose RRULE internals."""

from app.display import WEEKDAYS


def recurrence_label(values):
    if not values:
        return "без повтора"
    labels = []
    for value in values:
        if not value.startswith("RRULE:"):
            labels.append("исключения изменены")
            continue
        fields = dict(part.split("=", 1) for part in value[6:].split(";") if "=" in part)
        frequency = {
            "DAILY": "ежедневно",
            "WEEKLY": "еженедельно",
            "MONTHLY": "ежемесячно",
            "YEARLY": "ежегодно",
        }.get(fields.get("FREQ"), "повторяется")
        days = {
            key: WEEKDAYS[i] for i, key in enumerate(("MO", "TU", "WE", "TH", "FR", "SA", "SU"))
        }
        label = frequency
        if fields.get("BYDAY"):
            label += ": " + ", ".join(
                days.get(k, "по правилу календаря") for k in fields["BYDAY"].split(",")
            )
        if fields.get("INTERVAL", "1") != "1":
            label += "; интервал: " + fields["INTERVAL"]
        if fields.get("COUNT"):
            label += "; встреч: " + fields["COUNT"]
        elif fields.get("UNTIL"):
            from datetime import datetime

            from app.display import date_label

            try:
                label += "; по " + date_label(
                    datetime.strptime(fields["UNTIL"][:8], "%Y%m%d").date()
                )
            except ValueError:
                label += "; ограничено датой"
        else:
            label += "; без даты окончания"
        labels.append(label)
    return "; ".join(labels)


def difference_excerpt(before, after):
    """For long descriptions show the actual changed region, not identical prefixes."""
    common = 0
    for a, b in zip(before, after, strict=False):
        if a != b:
            break
        common += 1
    offset = max(0, common - 35) if common > 100 else 0

    def clip(value):
        return (
            ("…" if offset else "")
            + value[offset : offset + 150]
            + ("…" if len(value) > offset + 150 else "")
        )

    return clip(before), clip(after)
