"""Task list catalogue is fetched outside transactions. Buttons set explicit owner preferences."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from secrets import token_hex

import httpx

from app.db import GoogleConnection, Owner, TaskAccess, now
from app.google import GoogleProblem
from app.google_tasks import access_token, task_lists
from app.schedule import wake_schedule


@dataclass
class Catalogue:
    account: str | None = None
    grant: str | None = None
    items: list | None = None
    checked: str | None = None
    error: str | None = None


async def load(ui, data):
    """Read a snapshot, release the connection, then do bounded Google I/O if needed."""
    async with ui.sessions() as session:
        conn = await session.get(GoogleConnection, ui.settings.owner_telegram_id)
        account = conn.account_calendar_id if conn else None
        row = await session.get(TaskAccess, (conn.owner_id, account)) if account else None
    result = Catalogue(account=account, grant=row.refresh_cipher if row else None)
    if (
        not row
        or data in ("tasks:connect", "tasks:reconnect_write")
        or (data == "tasks:enable" and not row.write_granted)
    ):
        return result
    cache = ui.vault.open_json(row.menu_cipher) if row.menu_cipher else {}
    if (
        data.startswith(("tasks:on:", "tasks:off:"))
        and cache.get("checked")
        and datetime.fromisoformat(cache["checked"]) > now() - timedelta(minutes=2)
        and row.expires_at > now() + timedelta(seconds=60)
    ):
        result.items, result.checked = cache["items"], cache["checked"]
        return result
    try:
        async with asyncio.timeout(10):
            token = await access_token(row, ui.google, ui.sessions)
            try:
                result.items = await task_lists(token)
            except GoogleProblem as exc:
                if exc.kind != "unauthorized":
                    raise
                token = await access_token(row, ui.google, ui.sessions, force=True)
                result.items = await task_lists(token)
        result.checked = now().isoformat()
    except GoogleProblem as exc:
        result.error = exc.kind
    except (TimeoutError, httpx.HTTPError, ValueError):
        result.error = "tasks_read"
    result.grant = row.refresh_cipher
    return result


def set_selected(row, vault, list_id, enabled):
    selected = set(vault.open_json(row.lists_cipher))
    if (list_id in selected) == enabled:
        return False
    if enabled:
        selected.add(list_id)
    else:
        selected.remove(list_id)
    row.lists_cipher = vault.seal_json(sorted(selected))
    return True


async def render(session, ui, data, catalogue, message_id):
    from app.telegram_ui import LABEL, TEXT, button, nav, view

    owner = await session.get(Owner, ui.settings.owner_telegram_id)
    rollover_time = owner.rollover_time
    conn = await ui.google.connection(session)
    if not conn.account_calendar_id:
        return view(
            TEXT["google_errors"]["not_connected"], [[button(LABEL["google"], "google")], nav()]
        )
    row = await session.get(
        TaskAccess, (conn.owner_id, conn.account_calendar_id), with_for_update=True
    )
    if catalogue.account != conn.account_calendar_id or catalogue.grant != (
        row.refresh_cipher if row else None
    ):
        return view(TEXT["task_stale"], [[button(LABEL["tasks_refresh"], "tasks")], nav()])
    need_write = (
        data == "tasks:reconnect_write"
        or data == "tasks:enable"
        and (not row or not row.write_granted)
    )
    auth_error = catalogue.error in ("tasks_access", "unauthorized")
    if auth_error and row:
        need_write = row.write_granted and row.rollover_enabled
        row.menu_cipher = None
        row.rollover_enabled = False
    if need_write or data == "tasks:connect" or not row or auth_error:
        url = await ui.google.authorization_url(session, tasks=True, write_tasks=need_write)
        label = LABEL["authorize_rollover"] if need_write else LABEL["authorize_tasks"]
        rows = [[{"text": label, "url": url}]]
        if not need_write:
            rows.append(
                [
                    button(
                        LABEL["enable_rollover"].format(time=rollover_time), "tasks:reconnect_write"
                    )
                ]
            )
        text = (
            TEXT["task_auth_required"]
            if auth_error
            else TEXT["task_write_link" if need_write else "task_link"].format(time=rollover_time)
        )
        return view(text, rows + [nav()])
    if data == "tasks:disable":
        row.rollover_enabled = False
        await wake_schedule(session, ui.settings)
    if catalogue.error or catalogue.items is None:
        row.menu_cipher = None
        reconnect = (
            "tasks:reconnect_write"
            if row.write_granted and row.rollover_enabled
            else "tasks:connect"
        )
        return view(
            TEXT["task_error"],
            [
                [button(LABEL["tasks_refresh"], "tasks")],
                [button(LABEL["tasks_reconnect"], reconnect)],
                nav(),
            ],
        )
    cached = ui.vault.open_json(row.menu_cipher) if row.menu_cipher else {}
    # A slower read cannot replace a newer snapshot of the same grant.
    if cached.get("checked", "") > catalogue.checked:
        items, checked = cached["items"], cached["checked"]
    else:
        items, checked = catalogue.items, catalogue.checked
    keys = {
        sha256((conn.account_calendar_id + "\0" + item["id"]).encode()).hexdigest()[:24]: item
        for item in items
    }
    generation = cached.get("generation") or token_hex(5)
    parts = data.split(":")
    toggle = len(parts) >= 2 and parts[1] in ("on", "off")
    page_text = parts[3] if toggle and len(parts) >= 4 else parts[-1]
    page = int(page_text) if page_text.isascii() and page_text.isdigit() else 0
    stale = False
    if toggle:
        item = keys.get(parts[2]) if len(parts) in (4, 5) else None
        current = len(parts) == 5 and parts[-1] == generation
        # Unversioned buttons have no evidence of which preference revision was shown.
        # Redraw them once without applying an action; the returned buttons are versioned.
        before = len(ui.vault.open_json(row.lists_cipher))
        if not item or not current:
            stale = True
        elif set_selected(row, ui.vault, item["id"], parts[1] == "on"):
            generation = token_hex(5)
            await wake_schedule(session, ui.settings)
    elif data == "tasks:enable" and row.write_granted:
        row.rollover_enabled = True
        await wake_schedule(session, ui.settings)
    row.menu_cipher = ui.vault.seal_json(
        {"items": items, "checked": checked, "generation": generation}
    )
    selected = set(ui.vault.open_json(row.lists_cipher))
    ordered = sorted(keys.items(), key=lambda pair: (pair[1]["title"].casefold(), pair[0]))
    page = min(page, max(0, (len(ordered) - 1) // 8))
    rows = []
    for key, item in ordered[page * 8 : page * 8 + 8]:
        active = item["id"] in selected
        rows.append(
            [
                button(
                    ("✅ " if active else "☐ ") + item["title"][:80],
                    f"tasks:{'off' if active else 'on'}:{key}:{page}:{generation}",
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
    action = "disable" if row.rollover_enabled and row.write_granted else "enable"
    rows.append([button(LABEL[action + "_rollover"].format(time=rollover_time), "tasks:" + action)])
    text = TEXT["task_choose"] if items else TEXT["task_empty"]
    text += "\n" + TEXT["task_selected"].format(count=sum(i["id"] in selected for i in items))
    if stale:
        text = TEXT["task_stale"] + "\n" + text
    response = view(text, rows + [nav()])
    if toggle:
        response["task_selection"] = {
            "format": len(parts),
            "list_found": item is not None,
            "generation_match": current,
            "before": before,
            "after": len(selected),
            "decision": "stale" if stale else "changed" if len(selected) != before else "unchanged",
        }
    return response
