"""Calendar event access with token refresh outside owner transactions."""

import hashlib
import json
from datetime import datetime, timedelta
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
        return [c for c in result if c["title"].strip().casefold() != TEST_TITLE]

    async def request(self, method, calendar_id, account, event_id=None, **kwargs):
        url = EVENTS_URL + "/" + quote(calendar_id, safe="") + "/events"
        if event_id:
            url += "/" + quote(event_id, safe="")
        for attempt in range(2):
            access, _ = await self.token(account, force=bool(attempt))
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    response = await client.request(
                        method, url, headers={"Authorization": "Bearer " + access}, **kwargs
                    )
            except httpx.HTTPError:
                raise GoogleProblem(
                    "write_uncertain" if method == "POST" else "temporary_error"
                ) from None
            if response.status_code != 401:
                return response
        raise GoogleProblem("reauthorize")

    async def conflicts(self, calendars, start, end, account, exclude=None):
        interval = (datetime.fromisoformat(start), datetime.fromisoformat(end))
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
                    if event.get("id") == exclude:
                        continue
                    busy = busy_interval(event, data.get("timeZone", cal["timezone"]))
                    if busy is None or not overlaps(interval, busy):
                        continue
                    item = {
                        "calendar": cal["title"],
                        "title": event.get("summary", "занято")[:160],
                        "start": busy[0].isoformat(),
                        "end": busy[1].isoformat(),
                    }
                    material = (cal["google_id"], event["id"], item)
                    item["key"] = hashlib.sha256(
                        json.dumps(material, sort_keys=True).encode()
                    ).hexdigest()
                    result.append(item)
                page = data.get("nextPageToken")
                if not page:
                    break
                if page in seen:
                    raise GoogleProblem("pagination_error")
                seen.add(page)
            else:
                raise GoogleProblem("pagination_error")
        return result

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
    return {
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


def confirmed_result(result, operation, request_id):
    body = operation["body"]
    marker = result.get("extendedProperties", {}).get("private", {}).get("lesha_request")
    if (
        result.get("id") != body["id"]
        or marker != request_id
        or result.get("status") == "cancelled"
        or not result.get("htmlLink")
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
    return {"id": result["id"], "htmlLink": result["htmlLink"]}
