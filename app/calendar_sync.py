"""Minute polling, durable unread changes and explicit acknowledgement."""

import asyncio
import copy
import hashlib
import json
from datetime import datetime, timedelta
from html import escape
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app import unread
from app.db import (
    Calendar,
    CalendarMutation,
    EventJob,
    GoogleConnection,
    Owner,
    UnreadItem,
    WriteOperation,
    lock_owner,
    now,
)
from app.display import date_label, escape_clipped, event_title, interval_label
from app.task_blocks import is_task_block, legacy_task_projection

JOB_ID = "calendar_sync:owner"


async def wake_sync(session, settings):
    if not (settings.calendar_sync_enabled and settings.change_notifications_enabled):
        return
    await session.execute(
        insert(EventJob)
        .values(
            id=JOB_ID, kind="calendar_sync", revision=1, status="pending", attempts=0, run_at=now()
        )
        .on_conflict_do_nothing()
    )
    row = await session.get(EventJob, JOB_ID, with_for_update=True)
    row.revision += 1
    row.run_at = now()
    if row.status == "done":
        row.status = "pending"


def projection(event):
    if event.get("status") == "cancelled":
        return None
    return {
        "title": str(event.get("summary") or "без названия")[:180],
        "start": event.get("start", {}),
        "end": event.get("end", {}),
        "location": str(event.get("location", ""))[:1000],
        "description": str(event.get("description", "")),
        "htmlLink": event.get("htmlLink", ""),
        "details": hashlib.sha256(
            json.dumps([event.get("summary"), event.get("location")], ensure_ascii=False).encode()
        ).hexdigest(),
        "recurrence": event.get("recurrence", []),
        "status": event.get("status", "confirmed"),
        "uid": event.get("iCalUID"),
        "id": event["id"],
        "original": event.get("originalStartTime", {}),
    }


def identity(value, cal_id):
    return hashlib.sha256(
        json.dumps(
            [value["uid"] or [cal_id, value["id"]], value["original"]], sort_keys=True
        ).encode()
    ).hexdigest()


def slot(value, timezone):
    if not value:
        return ""

    try:
        if value["start"].get("date"):
            return date_label(value["start"]["date"]) + " · весь день"
        start = datetime.fromisoformat(value["start"]["dateTime"]).astimezone(ZoneInfo(timezone))
        end = datetime.fromisoformat(value["end"]["dateTime"]).astimezone(ZoneInfo(timezone))
        return date_label(start.date()) + ", " + interval_label(start, end)
    except (KeyError, ValueError):
        return "время не указано"


def render_changes(changes, timezone):
    lines = ["<b>изменения в календарях</b>"]
    count = 0
    for change in changes.values():
        before, after = change["before"], change["after"]
        if before == after:
            continue
        value = after or before
        action = (
            "появился новый слот" if not before else "слот отменён" if not after else "слот изменён"
        )
        line = (
            f"\n{action}\n{event_title(value['title'], value.get('htmlLink'), 300)}"
            f"\nкалендарь: {escape_clipped(change['calendar'], 200)}"
        )
        if before and after and (before["start"], before["end"]) != (after["start"], after["end"]):
            line += (
                f"\nбыло: {escape(slot(before, timezone))}\nстало: {escape(slot(after, timezone))}"
            )
        else:
            line += "\n" + escape(slot(value, timezone))
        if before and after:
            for field, label in (
                ("title", "название"),
                ("location", "место"),
                ("description", "описание"),
                ("recurrence", "повтор"),
                ("status", "состояние"),
            ):
                if before.get(field) != after.get(field):

                    def display(value, field=field):
                        if field == "recurrence":
                            from app.sync_display import recurrence_label

                            return recurrence_label(value)
                        if field == "status":
                            return {
                                "confirmed": "подтверждено",
                                "tentative": "предварительно",
                                "cancelled": "отменено",
                            }.get(value, "обновлено")
                        return str(value or "не указано")

                    old, new = display(before.get(field)), display(after.get(field))
                    from app.sync_display import difference_excerpt

                    old, new = difference_excerpt(old, new)
                    line += f"\n{label}: {escape_clipped(old, 180)} → {escape_clipped(new, 180)}"
        if sum(map(len, lines)) + len(line) > 3500:
            break
        lines.append(line)
        count += 1
    total = sum(c["before"] != c["after"] for c in changes.values())
    if count < total:
        lines.append(f"\nещё изменений: {total - count}. подробности в календаре.")
    return "\n".join(lines) if total else ""


class CalendarSync:
    def __init__(self, pipe, clock=now):
        self.pipe, self.clock = pipe, clock

    async def save(self, job, data, acknowledge=False):
        p = self.pipe
        async with p.sessions.begin() as s:
            await lock_owner(s, p.settings.owner_telegram_id)
            row = await s.get(EventJob, job.id, with_for_update=True)
            if not row or row.lease_token != job.lease_token or row.lease_until <= now():
                return False
            # A menu toggle during an HTTP call invalidates that result.
            if not acknowledge and row.revision != job.revision:
                return False
            row.payload_cipher = p.vault.seal_json(data)
        return True

    async def page(self, cal, state, own):
        p = self.pipe
        params = dict(singleEvents="false", showDeleted="true", maxResults="250")
        if state.get("token"):
            params["syncToken"] = state["token"]
        if state.get("page"):
            params["pageToken"] = state["page"]
        response = await p.events.request("GET", cal.google_id, cal.account_id, params=params)
        if response.status_code == 410:
            state.clear()  # Expired token: silent complete baseline, never an initial flood.
            return []
        if response.status_code != 200:
            raise ValueError("calendar_read_failed")
        body = response.json()
        stage = state.setdefault("stage", {})
        for event in body.get("items", []):
            if is_task_block(event):
                stage[event["id"]] = {"task": True, "parent": None}
                continue
            stage[event["id"]] = {
                "value": projection(event),
                "own": own.get((cal.google_id, event.get("id")), own.get(event.get("id")))
                if isinstance(own, dict)
                else None,
                "parent": event.get("recurringEventId"),
                "original": event.get("originalStartTime"),
            }
        page = body.get("nextPageToken")
        if page:
            if page in state.get("pages", []):
                raise ValueError("repeated_page")
            state.setdefault("pages", []).append(page)
            state["page"] = page
            return []
        token = body.get("nextSyncToken")
        if not token:
            raise ValueError("missing_sync_token")
        events = state.setdefault("events", {})
        changes = []
        # Parents before exceptions, independent of API page ordering.
        for key, item in sorted(stage.items(), key=lambda pair: bool(pair[1]["parent"])):
            if item.get("task"):
                events.pop(key, None)
                continue
            before, after = events.get(key), item["value"]
            if legacy_task_projection(before):
                before = None
            if legacy_task_projection(after):
                events.pop(key, None)
                continue
            if key not in events and item["parent"] and item["original"]:
                parent = events.get(item["parent"])
                if parent:
                    before = copy.deepcopy(parent)
                    before.update(id=key, original=item["original"], recurrence=[])
                    kind = "date" if "date" in item["original"] else "dateTime"
                    try:
                        duration = datetime.fromisoformat(
                            parent["end"][kind]
                        ) - datetime.fromisoformat(parent["start"][kind])
                        start = datetime.fromisoformat(item["original"][kind])
                        end = start + duration
                        before["start"] = item["original"]
                        before["end"] = {
                            kind: end.date().isoformat() if kind == "date" else end.isoformat()
                        }
                    except (KeyError, ValueError):
                        before = None
            echo = item["own"]
            suppressed = bool(
                echo
                and echo["value"] == after
                and state.setdefault("echo_seen", {}).get(key) != echo["operation"]
            )
            if suppressed:
                state["echo_seen"][key] = echo["operation"]
            if state.get("token") and before != after and not suppressed:
                if before or after:
                    changes.append(
                        dict(before=before, after=after, calendar=cal.title, cal_id=cal.id)
                    )
            events[key] = after  # Tombstone prevents repeat cancellations of exceptions.
        state.update(
            token=token,
            stage={},
            page=None,
            pages=[],
            checked_at=self.clock().isoformat(),
            error=None,
        )
        return changes

    async def __call__(self, job):
        p, stamp = self.pipe, self.clock()
        async with p.sessions() as s:
            row = await s.get(EventJob, job.id)
            data = p.vault.open_json(row.payload_cipher) if row.payload_cipher else {}
            owner = await s.get(Owner, p.settings.owner_telegram_id)
            conn = await s.get(GoogleConnection, owner.id)
            calendars = list(await s.scalars(select(Calendar).where(Calendar.owner_id == owner.id)))
            operations = list(
                await s.scalars(select(WriteOperation).where(WriteOperation.status == "succeeded"))
            )
            own = {}
            for op in operations:
                result = p.vault.open_json(op.result_cipher) if op.result_cipher else {}
                if result.get("sync_projection"):
                    original = p.vault.open_json(op.payload_cipher)
                    own[(original["google_id"], op.event_id)] = dict(
                        value=result["sync_projection"], operation=op.request_id
                    )
            mutations = await s.scalars(
                select(CalendarMutation)
                .where(CalendarMutation.status == "done")
                .order_by(CalendarMutation.created_at)
            )
            for mutation in mutations:
                payload = p.vault.open_json(mutation.payload_cipher)
                for echo in payload.get("echoes", []):
                    own[(echo["calendar"], echo["id"])] = dict(
                        value=echo["value"], operation=mutation.id
                    )
        enabled = p.settings.calendar_sync_enabled and p.settings.change_notifications_enabled
        chosen = {
            str(c.id): c
            for c in calendars
            if enabled
            and (c.notify_changes or c.section in ("mine", "olya", "household"))
            and c.id != p.settings.test_calendar_id
            and c.available
            and conn
            and c.account_id == conn.account_calendar_id
        }
        if data.get("schema") != 2:
            # Old hashes cannot supply meaningful before-values: rebuild silently.
            data.update(schema=2, calendars={}, pending={}, due=None)
        records = data.setdefault("calendars", {})
        for key in list(records):
            if key not in chosen:
                del records[key]  # Re-enabling starts a fresh silent baseline.
        pending = data.setdefault("pending", {})
        for key in list(pending):
            if str(pending[key]["cal_id"]) not in chosen or legacy_task_projection(
                pending[key]["after"] or pending[key]["before"]
            ):
                del pending[key]
        if not pending:
            data["due"] = None
        # Legacy notifications are no longer expired automatically.
        await unread.cleanup(p)
        poll_due = (
            data.get("revision") != job.revision
            or datetime.fromisoformat(data.get("poll_at", stamp.isoformat())) <= stamp
        )
        if enabled and poll_due:
            for key, cal in chosen.items():
                old = records.get(key, {})
                working = copy.deepcopy(old)
                try:
                    async with asyncio.timeout(10):
                        changes = await self.page(cal, working, own)
                    records[key] = working
                    if changes:
                        from app.schedule import wake_schedule

                        async with p.sessions.begin() as session:
                            await lock_owner(session, owner.id)
                            await wake_schedule(session, p.settings)
                    for change in changes if cal.notify_changes else []:
                        ident = identity(change["after"] or change["before"], change["cal_id"])
                        if ident in pending:
                            pending[ident]["after"] = change["after"]
                        else:
                            pending[ident] = change
                except Exception as exc:
                    old["error"] = type(exc).__name__
                    records[key] = old
                if not await self.save(job, data):
                    return stamp
            data["revision"] = job.revision
            data["poll_at"] = (
                stamp + timedelta(seconds=1 if any(r.get("page") for r in records.values()) else 60)
            ).isoformat()
        if pending and not data.get("due"):
            data["due"] = (stamp + timedelta(seconds=30)).isoformat()
        if pending and datetime.fromisoformat(data["due"]) <= stamp:
            # Store all data and consume the batch in one transaction, before sendMessage.
            async with p.sessions.begin() as session:
                await lock_owner(session, owner.id)
                lease = await session.get(EventJob, job.id, with_for_update=True)
                if (
                    lease.lease_token != job.lease_token
                    or lease.revision != job.revision
                    or lease.lease_until <= now()
                ):
                    return stamp
                groups = {}
                for key, change in pending.items():
                    if change["before"] == change["after"]:
                        continue
                    value = change["after"] or change["before"]
                    group = str(change["cal_id"]) + ":" + str(value.get("uid") or key)
                    groups.setdefault(group, {})[key] = change
                for changes in groups.values():
                    first = next(iter(changes.values()))
                    session.add(
                        UnreadItem(
                            id=uuid4().hex,
                            owner_id=owner.id,
                            kind="changes",
                            payload_cipher=p.vault.seal_json(
                                dict(
                                    changes=changes,
                                    title=(first["after"] or first["before"])["title"],
                                    messages={},
                                )
                            ),
                            created_at=stamp,
                        )
                    )
                data.update(pending={}, due=None, delivery="stored")
                lease.payload_cipher = p.vault.seal_json(data)
                from app.schedule import wake_schedule

                await wake_schedule(session, p.settings)
        await self.deliver_unread(job, owner)
        if not await self.save(job, data):
            return stamp
        deadlines = [stamp + timedelta(seconds=60)]
        if enabled:
            deadlines.append(datetime.fromisoformat(data.get("poll_at", stamp.isoformat())))
        if data.get("due"):
            deadlines.append(datetime.fromisoformat(data["due"]))
        return max(stamp + timedelta(seconds=1), min(deadlines))

    async def deliver_unread(self, job, owner):
        p = self.pipe
        async with p.sessions() as s:
            identifiers = list(
                await s.scalars(
                    select(UnreadItem.id)
                    .where(
                        UnreadItem.owner_id == owner.id,
                        UnreadItem.read_at.is_(None),
                        UnreadItem.archived.is_(False),
                        UnreadItem.kind == "changes",
                        UnreadItem.delivery.in_(("prepared", "sending")),
                    )
                    .order_by(UnreadItem.created_at)
                    .limit(5)
                )
            )
        for identifier in identifiers:
            async with p.sessions.begin() as s:
                await lock_owner(s, owner.id)
                lease = await s.get(EventJob, job.id)
                if lease.lease_token != job.lease_token or lease.lease_until <= now():
                    return
                row = await s.get(UnreadItem, identifier)
                if row.delivery == "sending":
                    row.delivery = "uncertain"
                    continue
                if row.read_at or row.archived:
                    continue
                payload = p.vault.open_json(row.payload_cipher)
                row.delivery = "sending"
            rendered = render_changes(payload["changes"], owner.timezone)
            keyboard = unread.markup(identifier)
            if len(payload["changes"]) > 1:
                keyboard["inline_keyboard"].insert(
                    0, [{"text": "подробности", "callback_data": f"n:show:{identifier}"}]
                )
            try:
                sent = await p.bot.send_message(
                    chat_id=owner.id,
                    text=rendered,
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup.model_validate(keyboard),
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                    request_timeout=10,
                )
            except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
                async with p.sessions.begin() as s:
                    row = await s.get(UnreadItem, identifier, with_for_update=True)
                    row.delivery = "prepared"
                raise
            async with p.sessions.begin() as s:
                await lock_owner(s, owner.id)
                row = await s.get(UnreadItem, identifier)
                row.delivery = "sent"
                await unread.register_view(s, identifier, sent.message_id, p.vault)
