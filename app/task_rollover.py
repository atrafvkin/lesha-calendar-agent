"""One durable night per account, local date and timezone. Never insert or delete tasks."""

import asyncio
import hashlib
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.dialects.postgresql import insert

from app.db import EventJob, GoogleConnection, Owner, TaskAccess, now
from app.google import GoogleProblem
from app.google_tasks import BASE, access_token, day_items


async def plan_night(session, row, day, timezone, vault, rollover_time="23:55"):
    account_tag = hashlib.sha256((row.account_id + "\0" + timezone).encode()).hexdigest()[:20]
    job_id = f"tasks:{row.owner_id}:{day}:{account_tag}"
    at = datetime.combine(day, time.fromisoformat(rollover_time), ZoneInfo(timezone))
    await session.execute(
        insert(EventJob)
        .values(
            id=job_id,
            kind="task_rollover",
            revision=1,
            attempts=0,
            status="pending",
            run_at=at.astimezone(UTC),
            payload_cipher=vault.seal_json(
                {"account": row.account_id, "zone": timezone, "day": day.isoformat(), "done": []}
            ),
        )
        .on_conflict_do_update(
            index_elements=[EventJob.id],
            set_={"run_at": at.astimezone(UTC)},
            where=(EventJob.status == "pending")
            & (EventJob.attempts == 0)
            & (EventJob.run_at != at.astimezone(UTC)),
        )
    )


async def roll_night(pipe, job):
    owner_id = pipe.settings.owner_telegram_id
    cfg = pipe.vault.open_json(job.payload_cipher)
    account, zone, day = cfg["account"], cfg["zone"], date.fromisoformat(cfg["day"])
    tomorrow = day + timedelta(days=1)
    local = pipe.clock().astimezone(ZoneInfo(zone))
    # A missed night can still move to today. Never backdate after a longer outage.
    if local.date() > tomorrow:
        return False
    async with pipe.sessions.begin() as s:
        row = await s.get(TaskAccess, (owner_id, account), with_for_update=True)
        conn = await s.get(GoogleConnection, owner_id)
        owner = await s.get(Owner, owner_id)
        if (
            not conn
            or conn.account_calendar_id != account
            or owner.timezone != zone
            or not row
            or not row.write_granted
            or not row.rollover_enabled
        ):
            return False
        at = datetime.combine(day, time.fromisoformat(owner.rollover_time), local.tzinfo)
        if local < at:
            return at
        selected = pipe.vault.open_json(row.lists_cipher)
        if not selected:
            return False
    token = await access_token(row, pipe.events.google, pipe.sessions)

    # Read full pages before moving anything so mutation cannot invalidate a list cursor.
    retry = False
    processed = 0
    done = {tuple(pair) for pair in cfg["done"]}
    async with httpx.AsyncClient(timeout=5) as client:
        for list_id in selected:
            try:
                async with asyncio.timeout(10):
                    tasks = await day_items(client, token, list_id, day)
            except (httpx.HTTPError, TimeoutError, GoogleProblem, ValueError):
                retry = True
                continue
            for task in tasks:
                if (list_id, task["id"]) in done:
                    continue
                if not task.get("etag"):
                    retry = True
                    continue
                # Authorize dispatch here. Google checks the etag after commit.
                async with pipe.sessions.begin() as s:
                    conn = await s.get(GoogleConnection, owner_id, with_for_update=True)
                    owner = await s.get(Owner, owner_id)
                    current = await s.get(TaskAccess, (owner_id, account), with_for_update=True)
                    lease = await s.get(EventJob, job.id, with_for_update=True)
                    if (
                        not lease
                        or lease.lease_token != job.lease_token
                        or lease.lease_until <= now()
                        or not conn
                        or conn.account_calendar_id != account
                        or owner.timezone != zone
                        or not current
                        or not current.rollover_enabled
                        or not current.write_granted
                    ):
                        return False
                    if list_id not in pipe.vault.open_json(current.lists_cipher):
                        break
                target = (
                    BASE
                    + "/lists/"
                    + quote(list_id, safe="")
                    + "/tasks/"
                    + quote(task["id"], safe="")
                )
                try:
                    response = await client.patch(
                        target,
                        headers={"Authorization": "Bearer " + token, "If-Match": task["etag"]},
                        json={"due": tomorrow.isoformat() + "T00:00:00.000Z"},
                    )
                except httpx.HTTPError:
                    retry = True
                    continue
                if response.status_code in (404, 410):
                    continue
                if response.status_code != 200:
                    retry = True
                    continue
                content = response.json()
                if (
                    content.get("id") != task["id"]
                    or (content.get("due") or "")[:10] != tomorrow.isoformat()
                    or content.get("status") != "needsAction"
                ):
                    retry = True
                    continue
                async with pipe.sessions.begin() as s:
                    lease = await s.get(EventJob, job.id, with_for_update=True)
                    if not lease or lease.lease_token != job.lease_token:
                        return False
                    done.add((list_id, task["id"]))
                    cfg["done"] = sorted(done)
                    lease.payload_cipher = pipe.vault.seal_json(cfg)
                processed += 1
                if processed >= 25:
                    return now() + timedelta(seconds=2)
    if retry:
        raise GoogleProblem("tasks_retry_read")
    return False
