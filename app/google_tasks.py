"""Google Tasks authorization and daily projection, independent of event notifications."""

import asyncio
from datetime import timedelta
from urllib.parse import quote

import httpx

from app.db import GoogleConnection, Owner, TaskAccess, now
from app.google import TASK_SCOPES, TASK_WRITE_SCOPES, TOKEN_URL, GoogleProblem

BASE = "https://tasks.googleapis.com/tasks/v1"


async def save_access(session, google, conn, token, calendars, *, write=False):
    primary = next((c["id"] for c in calendars if c.get("primary")), None)
    if not primary or primary != conn.account_calendar_id:
        raise GoogleProblem("account_changed")
    if not set(TASK_WRITE_SCOPES if write else TASK_SCOPES).issubset(
        token.get("scope", "").split()
    ):
        raise GoogleProblem("missing_scopes")
    row = await session.get(TaskAccess, (conn.owner_id, primary), with_for_update=True)
    refresh = token.get("refresh_token")
    if not refresh and (row is None or write != row.write_granted):
        raise GoogleProblem("missing_refresh_token")
    if row is None:
        row = TaskAccess(
            owner_id=conn.owner_id, account_id=primary, lists_cipher=google.vault.seal_json([])
        )
        session.add(row)
    row.menu_cipher = None
    row.write_granted = row.rollover_enabled = write
    if refresh:
        row.refresh_cipher = google.vault.seal(refresh)
    row.access_cipher = google.vault.seal(token["access_token"])
    row.expires_at = now() + timedelta(seconds=int(token.get("expires_in", 3600)))


async def access_token(row, google, sessions, *, force=False):
    """row is a detached snapshot. Refresh outside SQL and replace only that grant."""
    original = row.refresh_cipher

    if not force and row.expires_at > now() + timedelta(seconds=60):
        return google.vault.open(row.access_cipher)
    try:
        async with google.oauth_client(
            TASK_WRITE_SCOPES if row.write_granted else TASK_SCOPES
        ) as client:
            token = await client.refresh_token(
                TOKEN_URL, refresh_token=google.vault.open(row.refresh_cipher)
            )
    except Exception as exc:
        if getattr(exc, "error", "") in ("invalid_grant", "invalid_scope", "unauthorized_client"):
            raise GoogleProblem("tasks_access") from None
        raise GoogleProblem("tasks_read") from None
    scopes = TASK_WRITE_SCOPES if row.write_granted else TASK_SCOPES
    if "scope" in token and not set(scopes).issubset(token["scope"].split()):
        raise GoogleProblem("tasks_access")
    async with sessions.begin() as session:
        saved = await session.get(TaskAccess, (row.owner_id, row.account_id), with_for_update=True)
        if (
            not saved
            or saved.refresh_cipher != original
            or saved.write_granted != row.write_granted
        ):
            raise GoogleProblem("account_changed")
        if saved.access_cipher != row.access_cipher:
            return google.vault.open(saved.access_cipher)
        saved.access_cipher = google.vault.seal(token["access_token"])
        if token.get("refresh_token") and token["refresh_token"] != google.vault.open(original):
            saved.refresh_cipher = google.vault.seal(token["refresh_token"])
            row.refresh_cipher = saved.refresh_cipher
        saved.expires_at = now() + timedelta(seconds=int(token.get("expires_in", 3600)))
    return token["access_token"]


async def pages(client, path, token, params):
    result, seen = [], set()
    while True:
        response = await client.get(
            BASE + path, headers={"Authorization": "Bearer " + token}, params=params
        )
        if response.status_code != 200:
            if response.status_code == 401:
                raise GoogleProblem("unauthorized")
            reasons = (
                {err.get("reason") for err in response.json().get("error", {}).get("errors", [])}
                if response.status_code == 403
                else set()
            )
            if reasons.intersection({"insufficientPermissions", "authError", "forbidden"}):
                raise GoogleProblem("tasks_access")
            raise GoogleProblem("tasks_read")
        data = response.json()
        result.extend(data.get("items", []))
        cursor = data.get("nextPageToken")
        if not cursor:
            return result
        if cursor in seen:
            raise GoogleProblem("pagination_error")
        seen.add(cursor)
        params = {**params, "pageToken": cursor}


async def task_lists(token):
    async with asyncio.timeout(8), httpx.AsyncClient(timeout=5) as client:
        return await pages(
            client,
            "/users/@me/lists",
            token,
            {"maxResults": 100, "fields": "nextPageToken,items(id,title)"},
        )


async def day_items(client, token, list_id, day):
    rows = await pages(
        client,
        "/lists/" + quote(list_id, safe="") + "/tasks",
        token,
        {
            "dueMin": (day - timedelta(days=1)).isoformat() + "T00:00:00Z",
            "dueMax": (day + timedelta(days=1)).isoformat() + "T00:00:00Z",
            "maxResults": 100,
            "showCompleted": "false",
            "showDeleted": "false",
            "showHidden": "false",
            "showAssigned": "true",
            "fields": "nextPageToken,items(id,title,status,due,etag,deleted,hidden)",
        },
    )
    by_id = {}
    for row in rows:
        if (
            row.get("due", "")[:10] == day.isoformat()
            and row.get("status") == "needsAction"
            and not row.get("deleted")
            and not row.get("hidden")
        ):
            by_id[row["id"]] = row
    return list(by_id.values())


async def schedule_tasks(pipe, day, timezone):
    async with pipe.sessions.begin() as session:
        conn = await session.get(GoogleConnection, pipe.settings.owner_telegram_id)
        if not conn or not conn.account_calendar_id:
            return None, False
        row = await session.get(
            TaskAccess, (conn.owner_id, conn.account_calendar_id), with_for_update=True
        )
        if row is None or not (selected := pipe.vault.open_json(row.lists_cipher)):
            return None, False
        if row.rollover_enabled and row.write_granted:
            from app.task_rollover import plan_night

            owner = await session.get(Owner, conn.owner_id)
            await plan_night(session, row, day, timezone, pipe.vault, owner.rollover_time)
    try:
        token = await access_token(row, pipe.events.google, pipe.sessions)
    except GoogleProblem:
        return [], True
    async with asyncio.timeout(10), httpx.AsyncClient(timeout=5) as client:
        results = await asyncio.gather(
            *(day_items(client, token, key, day) for key in selected), return_exceptions=True
        )
    titles = sorted(
        (
            " ".join((item.get("title") or "без названия").split())
            for group in results
            if isinstance(group, list)
            for item in group
        ),
        key=str.casefold,
    )
    return titles, any(isinstance(group, BaseException) for group in results)
