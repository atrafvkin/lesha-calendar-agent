"""Calendar event access with token refresh outside owner transactions."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import httpx
from sqlalchemy import select

from app.db import Calendar, GoogleConnection, lock_owner, now
from app.event_rules import busy_interval, overlaps
from app.google import TOKEN_URL, GoogleProblem

EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars"
TEST_TITLE = "тесты календарного агента"


def calendar_data(c, remote):
    return {
        "id": c.id,
        "google_id": c.google_id,
        "account_id": c.account_id,
        "title": c.title,
        "purpose": c.purpose,
        "description": c.google_description,
        "busy": c.busy,
        "section": c.section,
        "available": c.available,
        "role": c.access_role,
        "timezone": remote.get(c.google_id, {}).get("timeZone", "UTC"),
    }


class GoogleEvents:
    def __init__(self, settings, sessions, google, vault):
        self.settings, self.sessions, self.google, self.vault = settings, sessions, google, vault

    async def token(self, expected_account=None, force=False):
        async with self.sessions() as s:
            conn = await s.get(GoogleConnection, self.settings.owner_telegram_id)
            if not conn or conn.status not in ("connected", "api_error") or not conn.refresh_cipher:
                raise GoogleProblem("reauthorize")
            account, refresh = conn.account_calendar_id, conn.refresh_cipher
            if expected_account and expected_account != account:
                raise GoogleProblem("account_changed")
            if not force and conn.access_cipher and conn.expires_at > now() + timedelta(seconds=90):
                return self.vault.open(conn.access_cipher), account
        try:
            async with self.google.oauth_client() as client:
                token = await client.refresh_token(
                    TOKEN_URL, refresh_token=self.vault.open(refresh)
                )
        except Exception:
            raise GoogleProblem("reauthorize") from None
        async with self.sessions.begin() as s:
            await lock_owner(s, self.settings.owner_telegram_id)
            conn = await s.get(GoogleConnection, self.settings.owner_telegram_id)
            if conn.account_calendar_id != account or conn.refresh_cipher != refresh:
                raise GoogleProblem("account_changed")
            conn.access_cipher = self.vault.seal(token["access_token"])
            if token.get("refresh_token"):
                conn.refresh_cipher = self.vault.seal(token["refresh_token"])
            conn.expires_at = now() + timedelta(seconds=int(token.get("expires_in", 3600)))
        return token["access_token"], account

    async def fresh_calendars(self, expected_account=None):
        access, account = await self.token(expected_account)
        try:
            remote = await self.google.fetch_calendars(access)
        except GoogleProblem as exc:
            if exc.kind != "unauthorized":
                raise
            access, account = await self.token(account, force=True)
            remote = await self.google.fetch_calendars(access)
        async with self.sessions.begin() as s:
            await lock_owner(s, self.settings.owner_telegram_id)
            conn = await s.get(GoogleConnection, self.settings.owner_telegram_id)
            if conn.account_calendar_id != account:
                raise GoogleProblem("account_changed")
            await self.google.save_calendars(s, conn, remote)
            await s.flush()
            rows = (
                await s.scalars(
                    select(Calendar)
                    .where(
                        Calendar.owner_id == self.settings.owner_telegram_id,
                        Calendar.account_id == account,
                    )
                    .order_by(Calendar.id)
                )
            ).all()
            by_id = {c["id"]: c for c in remote}
            return account, [calendar_data(c, by_id) for c in rows]

    def writable(self, calendars):
        result = [c for c in calendars if c["available"] and c["role"] in ("owner", "writer")]
        if self.settings.event_write_mode == "test":
            return [
                c
                for c in result
                if c["id"] == self.settings.test_calendar_id
                and c["title"].strip().casefold() == TEST_TITLE
            ]
        return [
            c
            for c in result
            if c["title"].strip().casefold() != TEST_TITLE
            and c["id"] != self.settings.test_calendar_id
        ]

    async def request(
        self, method, calendar_id, account, event_id=None, instances=False, move=False, **kwargs
    ):
        url = EVENTS_URL + "/" + quote(calendar_id, safe="") + "/events"
        if event_id:
            url += "/" + quote(event_id, safe="")
        if instances:
            if method != "GET" or not event_id:
                raise ValueError("instances is read only")
            url += "/instances"
        if move:
            if method != "POST" or not event_id or instances:
                raise ValueError("move needs one existing event")
            url += "/move"
        extra_headers = kwargs.pop("headers", {})
        for attempt in range(2):
            access, _ = await self.token(account, force=bool(attempt))
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    response = await client.request(
                        method,
                        url,
                        headers={**extra_headers, "Authorization": "Bearer " + access},
                        **kwargs,
                    )
            except httpx.HTTPError:
                raise GoogleProblem(
                    "write_uncertain"
                    if method in ("POST", "PATCH", "PUT", "DELETE")
                    else "temporary_error"
                ) from None
            if response.status_code != 401:
                return response
        raise GoogleProblem("reauthorize")

    async def conflicts(self, calendars, start, end, account, exclude=None, intervals=None):
        candidates = intervals or [{"start": start, "end": end}]
        ranges = [
            (
                datetime.fromisoformat(i["start"]).astimezone(UTC),
                datetime.fromisoformat(i["end"]).astimezone(UTC),
            )
            for i in candidates
        ]
        result = []
        for cal in calendars:
            if not cal["busy"]:
                continue
            if not cal["available"] or cal["role"] not in ("reader", "writer", "owner"):
                raise GoogleProblem("busy_unavailable")
            page, seen = None, set()
            for _ in range(100):
                params = {
                    "timeMin": start,
                    "timeMax": end,
                    "singleEvents": "true",
                    "showDeleted": "false",
                    "maxResults": "250",
                    "orderBy": "startTime",
                }
                if page:
                    params["pageToken"] = page
                response = await self.request("GET", cal["google_id"], account, params=params)
                if response.status_code != 200:
                    raise GoogleProblem("check_failed")
                data = response.json()
                for event in data.get("items", []):
                    if exclude and (
                        event.get("id") == exclude or event.get("recurringEventId") == exclude
                    ):
                        continue
                    busy = busy_interval(event, data.get("timeZone", cal["timezone"]))
                    if busy is None:
                        continue
                    for interval in ranges:
                        if not overlaps(interval, busy):
                            continue
                        item = {
                            "calendar": cal["title"][:120],
                            "title": (event.get("summary") or "")[:160],
                            "start": busy[0].isoformat(),
                            "end": busy[1].isoformat(),
                        }
                        if intervals:
                            item["occurrence"] = interval[0].isoformat()
                        material = (cal["google_id"], event["id"], item)
                        item["key"] = hashlib.sha256(
                            json.dumps(material, sort_keys=True).encode()
                        ).hexdigest()
                        result.append(item)
                        if len(result) > 1000:
                            raise GoogleProblem("check_limit")
                page = data.get("nextPageToken")
                if not page:
                    break
                if page in seen:
                    raise GoogleProblem("pagination_error")
                seen.add(page)
            else:
                raise GoogleProblem("pagination_error")
        return sorted(
            {c["key"]: c for c in result}.values(),
            key=lambda c: (c.get("occurrence", c["start"]), c["key"]),
        )

    async def get(self, operation):
        response = await self.request(
            "GET", operation["google_id"], operation["account"], operation["body"]["id"]
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise GoogleProblem("write_uncertain")
        return response.json()

    async def insert(self, operation):
        response = await self.request(
            "POST",
            operation["google_id"],
            operation["account"],
            json=operation["body"],
            params={"sendUpdates": "none"},
        )
        if response.status_code in (200, 201):
            return response.json()
        if response.status_code in (400, 403, 404):
            raise GoogleProblem("write_rejected")
        # Includes 409, 429, and 5xx: reconcile by the saved ID before another POST.
        raise GoogleProblem("write_uncertain")


def event_body(request_id, event_id, draft):
    body = {
        "id": event_id,
        "summary": draft["summary"],
        "location": draft["location"],
        "description": draft["description"],
        "start": {"dateTime": draft["start"]},
        "end": {"dateTime": draft["end"]},
        "reminders": {"useDefault": False},
        "extendedProperties": {"private": {"lesha_request": request_id}},
        "transparency": "opaque",
    }
    if draft.get("recurrence"):
        body["recurrence"] = draft["recurrence"]
        for field in ("start", "end"):
            body[field]["timeZone"] = draft["timezone"]
    return body


def confirmed_result(result, operation, request_id):
    body = operation["body"]
    marker = result.get("extendedProperties", {}).get("private", {}).get("lesha_request")
    if (
        result.get("id") != body["id"]
        or marker != request_id
        or result.get("status") == "cancelled"
    ):
        raise GoogleProblem("write_uncertain")
    for field in ("start", "end"):
        try:
            actual = datetime.fromisoformat(result[field]["dateTime"].replace("Z", "+00:00"))
            expected = datetime.fromisoformat(body[field]["dateTime"])
        except (KeyError, ValueError):
            raise GoogleProblem("write_uncertain") from None
        if actual != expected:
            raise GoogleProblem("write_uncertain")
    if result.get("summary") != body["summary"]:
        raise GoogleProblem("write_uncertain")
    from app.recurring import normalized_recurrence

    try:
        if normalized_recurrence(result.get("recurrence")) != normalized_recurrence(
            body.get("recurrence")
        ):
            raise ValueError("recurrence mismatch")
        if body.get("recurrence") and any(
            result[field].get("timeZone") != body[field]["timeZone"] for field in ("start", "end")
        ):
            raise ValueError("recurrence zone mismatch")
    except (ValueError, KeyError, TypeError):
        raise GoogleProblem("write_uncertain") from None
    return {"id": result["id"], "htmlLink": result.get("htmlLink")}
