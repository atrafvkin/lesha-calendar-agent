"""Owner chooses task lists by stable account-bound buttons."""

from hashlib import sha256

import httpx

from app.db import TaskAccess
from app.google import GoogleProblem
from app.google_tasks import access_token, task_lists
from app.schedule import wake_schedule


async def render(session, ui, data):
    from app.telegram_ui import LABEL, TEXT, button, nav, view

    conn = await ui.google.connection(session)
    if not conn.account_calendar_id:
        return view(
            TEXT["google_errors"]["not_connected"], [[button(LABEL["google"], "google")], nav()]
        )
    key = (conn.owner_id, conn.account_calendar_id)
    row = await session.get(TaskAccess, key, with_for_update=True)
    if data == "tasks:enable" and (row is None or not row.write_granted):
        url = await ui.google.authorization_url(session, tasks=True, write_tasks=True)
        return view(
            TEXT["task_write_link"], [[{"text": LABEL["authorize_rollover"], "url": url}], nav()]
        )
    if data == "tasks:connect" or row is None:
        url = await ui.google.authorization_url(session, tasks=True)
        return view(
            TEXT["task_link"],
            [
                [{"text": LABEL["authorize_tasks"], "url": url}],
                [button(LABEL["enable_rollover"], "tasks:enable")],
                nav(),
            ],
        )
    if data in ("tasks:disable", "tasks:enable"):
        row.rollover_enabled = data == "tasks:enable" and row.write_granted
        await wake_schedule(session, ui.settings)
    try:
        items = await task_lists(await access_token(row, ui.google))
    except (TimeoutError, httpx.HTTPError, ValueError, GoogleProblem):
        return view(
            TEXT["task_error"], [[button(LABEL["authorize_tasks"], "tasks:connect")], nav()]
        )
    selected = set(ui.vault.open_json(row.lists_cipher))
    # Never interpret a stale row number or display title as another list.
    keys = {
        sha256((conn.account_calendar_id + "\0" + item["id"]).encode()).hexdigest()[:24]: item
        for item in items
    }
    parts = data.split(":")
    page = int(parts[-1]) if parts[-1].isdigit() else 0
    if len(parts) == 4 and parts[1] in ("on", "off"):
        item = keys.get(parts[2])
        if item is None:
            return view(TEXT["invalid_button"], [nav("tasks")])
        if parts[1] == "on":
            selected.add(item["id"])
        else:
            selected.discard(item["id"])
        row.lists_cipher = ui.vault.seal_json(sorted(selected))
        await wake_schedule(session, ui.settings)
    ordered = sorted(keys.items(), key=lambda pair: (pair[1]["title"].casefold(), pair[0]))
    page = min(page, max(0, (len(ordered) - 1) // 8))
    rows = []
    for ident, item in ordered[page * 8 : page * 8 + 8]:
        active = item["id"] in selected
        rows.append(
            [
                button(
                    ("☑ " if active else "☐ ") + item["title"][:80],
                    f"tasks:{'off' if active else 'on'}:{ident}:{page}",
                )
            ]
        )
    pages = []
    if page:
        pages.append(button(LABEL["previous"], f"tasks:{page - 1}"))
    if (page + 1) * 8 < len(ordered):
        pages.append(button(LABEL["next"], f"tasks:{page + 1}"))
    if pages:
        rows.append(pages)
    action = "disable" if row.rollover_enabled else "enable"
    rows.append([button(LABEL[action + "_rollover"], "tasks:" + action)])
    return view(TEXT["task_choose"] if items else TEXT["task_empty"], rows + [nav()])
