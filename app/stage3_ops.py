"""Read-only live audit of recorded test parents/instances, including after day 90."""

import argparse
import asyncio
import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.config import Settings
from app.db import Calendar, EventRequest, WriteOperation, make_database
from app.google import GoogleService
from app.google_events import TEST_TITLE, GoogleEvents, confirmed_result
from app.recurring import DAYS, normalized_recurrence
from app.security import Vault


async def instances(events, op, start, end):
    items, page, seen = [], None, set()
    for _ in range(100):
        params = {"timeMin": start, "timeMax": end, "maxResults": "250", "showDeleted": "false"}
        if page:
            params["pageToken"] = page
        response = await events.request(
            "GET", op["google_id"], op["account"], op["body"]["id"], instances=True, params=params
        )
        if response.status_code in (404, 410):
            return []
        if response.status_code != 200:
            raise RuntimeError("instances_unavailable")
        data = response.json()
        items.extend(e for e in data.get("items", []) if e.get("status") != "cancelled")
        page = data.get("nextPageToken")
        if not page:
            return items
        if page in seen:
            raise RuntimeError("instances_pagination")
        seen.add(page)
    raise RuntimeError("instances_limit")


async def main(cleaned):
    settings = Settings()
    engine, sessions = make_database(settings.sql_url)
    vault = Vault(settings.token_encryption_key.get_secret_value())
    events = GoogleEvents(settings, sessions, GoogleService(settings, vault), vault)
    try:
        async with sessions() as s:
            test = await s.scalar(select(Calendar).where(Calendar.id == settings.test_calendar_id))
            if not test or test.title.strip().casefold() != TEST_TITLE:
                raise RuntimeError("not_test_calendar")
            ops = list(await s.scalars(select(WriteOperation).order_by(WriteOperation.created_at)))
            requests = {r.id: r for r in await s.scalars(select(EventRequest))}
        audited = 0
        for op in ops:
            data = vault.open_json(op.payload_cipher)
            req = requests[op.request_id]
            payload = vault.open_json(req.payload_cipher)
            if not data["body"].get("recurrence") or data["google_id"] != test.google_id:
                continue
            if (
                not data["body"]["summary"].startswith("[тест]")
                or payload.get("write_mode") != "test"
            ):
                raise RuntimeError("not_recorded_test")
            if (op.status == "test_cleaned") != cleaned:
                continue
            d = payload["resolved"]
            tz = ZoneInfo(d["timezone"])
            first = datetime.fromisoformat(d["start"]).astimezone(tz)
            end = (first + timedelta(days=118)).isoformat()
            parent_response = await events.request(
                "GET", data["google_id"], data["account"], op.event_id
            )
            items = await instances(events, data, first.isoformat(), end)
            if cleaned:
                if items or not (
                    parent_response.status_code in (404, 410)
                    or (
                        parent_response.status_code == 200
                        and parent_response.json().get("status") == "cancelled"
                    )
                ):
                    raise RuntimeError("test_series_not_removed")
                print(
                    json.dumps({"id": req.id[:8], "removed_parent_and_instances": True}), flush=True
                )
                audited += 1
                continue
            if parent_response.status_code != 200:
                raise RuntimeError("parent_missing")
            parent = parent_response.json()
            confirmed_result(parent, data, req.id)
            days, count, until = normalized_recurrence(parent["recurrence"])
            expected = []
            duration = datetime.fromisoformat(d["end"]).astimezone(UTC) - first.astimezone(UTC)
            for offset in range(118):
                local = first + timedelta(days=offset)
                if DAYS[local.weekday()] not in days:
                    continue
                if until and local.astimezone(UTC) > until:
                    break
                if count is not None and len(expected) >= count:
                    break
                expected.append(local.astimezone(UTC))
            actual = sorted(
                datetime.fromisoformat(e["start"]["dateTime"].replace("Z", "+00:00")).astimezone(
                    UTC
                )
                for e in items
            )
            if actual != expected:
                raise RuntimeError("google_expansion_differs")
            for event in items:
                a = datetime.fromisoformat(
                    event["start"]["dateTime"].replace("Z", "+00:00")
                ).astimezone(UTC)
                b = datetime.fromisoformat(
                    event["end"]["dateTime"].replace("Z", "+00:00")
                ).astimezone(UTC)
                if b - a != duration or event.get("recurringEventId") != op.event_id:
                    raise RuntimeError("instance_duration_or_parent_differs")
            horizon = datetime.fromisoformat(d["horizon_until"]).astimezone(UTC)
            beyond = [a for a in actual if a >= horizon]
            if d["has_unchecked"] and count is None and until is None and not beyond:
                raise RuntimeError("infinite_series_ended_at_horizon")
            samples = sorted(set(actual[:2] + actual[-2:] + beyond[:1]))
            print(
                json.dumps(
                    {
                        "id": req.id[:8],
                        "parent_confirmed": True,
                        "rule": parent["recurrence"],
                        "timezone": d["timezone"],
                        "instances": len(items),
                        "after_90_days": len(beyond),
                        "utc_offsets": sorted({a.astimezone(tz).strftime("%z") for a in actual}),
                        "samples": [a.astimezone(tz).isoformat() for a in samples],
                    }
                ),
                flush=True,
            )
            audited += 1
        print(
            json.dumps(
                {
                    "series_audited": audited,
                    "cleaned": cleaned,
                    "recurring_enabled": settings.recurring_enabled,
                }
            ),
            flush=True,
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cleaned", action="store_true")
    args = parser.parse_args()
    try:
        asyncio.run(main(args.cleaned))
    except Exception as exc:
        print("series_audit_failed:" + type(exc).__name__, flush=True)
        raise SystemExit(1) from None
