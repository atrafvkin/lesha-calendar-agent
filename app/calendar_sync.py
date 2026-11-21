"""Durable incremental polling and short-lived change notifications, without watch channels."""

import asyncio
import copy
import hashlib
import json
from datetime import datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import LinkPreviewOptions
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.db import Calendar, EventJob, GoogleConnection, Owner, WriteOperation, lock_owner, now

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
        "description": hashlib.sha256(str(event.get("description", "")).encode()).hexdigest(),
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

    def part(obj):
        if obj.get("date"):
            return datetime.fromisoformat(obj["date"]).strftime("%d.%m.%Y")
        try:
            return (
                datetime.fromisoformat(obj["dateTime"])
                .astimezone(ZoneInfo(timezone))
                .strftime("%d.%m %H:%M")
            )
        except (KeyError, ValueError):
            return "время не указано"

    if value["start"].get("date"):
        return part(value["start"]) + " · весь день"
    return part(value["start"]) + "–" + part(value["end"])


def render_changes(changes, timezone):
    lines = ["<b>изменения в календарях</b>"]
    count = 0
    for change in changes.values():
        before, after = change["before"], change["after"]
        if before == after:
            continue
        value = after or before
        action = "добавлено" if not before else "отменено" if not after else "изменено"
        line = f"\n<b>{escape(change['calendar'][:100])}</b>\n{escape(value['title'])}: {action}"
        if before and after and (before["start"], before["end"]) != (after["start"], after["end"]):
            line += (
                f"\nбыло: {escape(slot(before, timezone))}\nстало: {escape(slot(after, timezone))}"
            )
        else:
            line += "\n" + escape(slot(value, timezone))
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
            stage[event["id"]] = {
                "value": projection(event),
                "own": event.get("id") in own,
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
            before, after = events.get(key), item["value"]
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
            if state.get("token") and before != after and not (before is None and item["own"]):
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
            own = set(await s.scalars(select(WriteOperation.event_id)))
        enabled = p.settings.calendar_sync_enabled and p.settings.change_notifications_enabled
        chosen = {
            str(c.id): c
            for c in calendars
            if enabled
            and c.notify_changes
            and c.available
            and conn
            and c.account_id == conn.account_calendar_id
        }
        records = data.setdefault("calendars", {})
        for key in list(records):
            if key not in chosen:
                del records[key]  # Re-enabling starts a fresh silent baseline.
        pending = data.setdefault("pending", {})
        for key in list(pending):
            if str(pending[key]["cal_id"]) not in chosen:
                del pending[key]
        if not pending:
            data["due"] = None
        # Delete only acknowledged notification IDs, even if notifications were disabled.
        delivered = data.setdefault("delivered", [])
        due_deletions = [
            item
            for item in delivered
            if item["status"] == "sent" and datetime.fromisoformat(item["expires"]) <= stamp
        ]
        for item in due_deletions[:5]:
            if not await self.save(job, data):
                return stamp
            try:
                await p.bot.delete_message(
                    chat_id=owner.id, message_id=item["id"], request_timeout=10
                )
                item["status"] = "deleted"
            except TelegramBadRequest as exc:
                item["status"] = "missing" if "not found" in str(exc).lower() else "not_deletable"
            except TelegramForbiddenError:
                item["status"] = "forbidden"
            except Exception:
                item["expires"] = (stamp + timedelta(seconds=30)).isoformat()
        data["delivered"] = [
            i
            for i in delivered
            if i["status"] == "sent"
            or datetime.fromisoformat(i["expires"]) > stamp - timedelta(days=2)
        ]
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
                    for change in changes:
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
                stamp
                + timedelta(seconds=1 if any(r.get("page") for r in records.values()) else 300)
            ).isoformat()
        if pending and not data.get("due"):
            data["due"] = (stamp + timedelta(seconds=30)).isoformat()
        if data.get("delivery") == "sending":
            # Telegram cannot look up a lost sendMessage result. Never resend blindly.
            data["delivery"] = "uncertain"
        if (
            pending
            and data.get("delivery") != "uncertain"
            and datetime.fromisoformat(data["due"]) <= stamp
        ):
            rendered = render_changes(pending, owner.timezone)
            if rendered:
                data["delivery"] = "sending"
                if not await self.save(job, data):
                    return stamp
                try:
                    sent = await p.bot.send_message(
                        chat_id=owner.id,
                        text=rendered,
                        parse_mode="HTML",
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                        request_timeout=10,
                    )
                except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
                    data["delivery"] = "retry"
                    await self.save(job, data)
                    raise
                data["delivered"].append(
                    dict(
                        id=sent.message_id,
                        status="sent",
                        expires=(stamp + timedelta(seconds=120)).isoformat(),
                    )
                )
            data.update(pending={}, due=None, delivery="delivered")
            if not await self.save(job, data, acknowledge=True):
                return stamp
        if not await self.save(job, data):
            return stamp
        deadlines = [stamp + timedelta(seconds=300)]
        if enabled:
            deadlines.append(datetime.fromisoformat(data.get("poll_at", stamp.isoformat())))
        if data.get("due") and data.get("delivery") != "uncertain":
            deadlines.append(datetime.fromisoformat(data["due"]))
        deadlines.extend(
            datetime.fromisoformat(i["expires"]) for i in data["delivered"] if i["status"] == "sent"
        )
        return max(stamp + timedelta(seconds=1), min(deadlines))
