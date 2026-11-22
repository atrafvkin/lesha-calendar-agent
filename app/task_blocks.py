"""Recognize Google Calendar's time-block representation of a Google Task."""

import re

# REST v3 can omit taskId. Google then includes a canonical task deep link
# in the generated focusTime description. A regular meeting may also contain such a link.
TASK_LINK = re.compile(r"https://tasks\.google\.com/task/[A-Za-z0-9_-]+(?=[\s.\"'<)]|$)")


def is_task_block(event):
    return event.get("eventType") == "focusTime" and bool(
        event.get("taskId") or TASK_LINK.search(event.get("description") or "")
    )


def legacy_task_projection(value):
    # Old projections have no event type. Only the observed Google-generated
    # notice for this owner identifies them safely, including a later bare tombstone.
    description = (value or {}).get("description") or ""
    return description.startswith(
        "Изменения в названии, описании или прикрепленных файлах не сохранятся."
    ) and bool(TASK_LINK.search(description))
