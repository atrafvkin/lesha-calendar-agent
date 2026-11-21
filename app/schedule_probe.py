"""Explicit acceptance actions, confined to one marked event in the test calendar.

Never sends Telegram messages. The real persistent schedule worker observes changes.
"""

import argparse
import asyncio
import hashlib
import json
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.config import Settings
from app.db import Calendar, Owner, ScheduleState, lock_owner, make_database
from app.google import GoogleService
from app.google_events import TEST_TITLE, GoogleEvents
from app.schedule import Schedule, wake_schedule
from app.schedule_view import overlap_pairs, render_schedule
from app.security import Vault
from app.stage2_ops import BASELINE
from app.verify_connection import preferences_hash


async def main(action):
    settings = Settings()
    engine, sessions = make_database(settings.sql_url)
    vault = Vault(settings.token_encryption_key.get_secret_value())
    events = GoogleEvents(settings, sessions, GoogleService(settings, vault), vault)
    try:
        async with sessions() as s:
            owner = await s.get(Owner, settings.owner_telegram_id)
            calendars = list(await s.scalars(select(Calendar).order_by(Calendar.id)))
            cal = next(c for c in calendars if c.id == settings.test_calendar_id)
            row = await s.get(ScheduleState, owner.id)
            state = vault.open_json(row.payload_cipher) if row else {}
        if (
            cal.title.strip().casefold() != TEST_TITLE
            or preferences_hash([c for c in calendars if c.id != cal.id]) != BASELINE
        ):
            raise ValueError("test_calendar_or_baseline_mismatch")
        probe = state.get("probe")
        if action == "audit":
            from app.db import now

            local = now().astimezone(ZoneInfo(owner.timezone))
            pipe = SimpleNamespace(settings=settings, sessions=sessions, vault=vault, events=events)
            rows, errors = await Schedule(pipe).read(owner.timezone, local.date())
            note = (
                state.get("analyses", {}).get(local.date().isoformat(), {}).get("note", "")
                if overlap_pairs(rows) and not errors
                else ""
            )
            html = render_schedule(local.date(), owner.timezone, rows, errors, note)
            print(
                json.dumps(
                    dict(
                        delivery=state.get("delivery"),
                        message_id=state.get("message_id"),
                        source_matches_delivered=hashlib.sha256(html.encode()).hexdigest()
                        == state.get("digest"),
                        sections={
                            k: sum(r["section"] == k for r in rows)
                            for k in ("mine", "olya", "household")
                        },
                        unavailable=errors,
                        probe_visible=any(
                            r["title"] == "[тест] проверка обновления расписания" for r in rows
                        ),
                        probe_status=probe.get("status") if probe else None,
                        baseline_six_unchanged=True,
                    )
                )
            )
            return
        if not settings.schedule_enabled:
            raise ValueError("schedule_disabled")
        if action == "seed" and not probe:
            from app.db import now

            local = now().astimezone(ZoneInfo(owner.timezone))
            start = datetime.combine(local.date(), time(6), local.tzinfo)
            probe = dict(
                id=uuid4().hex,
                marker=uuid4().hex,
                section=cal.section,
                busy=cal.busy,
                notify=cal.notify_changes,
                status="prepared",
                start=start.isoformat(),
                end=(start + timedelta(minutes=15)).isoformat(),
            )
            async with sessions.begin() as s:
                await lock_owner(s, owner.id)
                row = await s.get(ScheduleState, owner.id)
                data = vault.open_json(row.payload_cipher)
                data["probe"] = probe
                row.payload_cipher = vault.seal_json(data)
        if not probe or probe.get("status") == "cleaned":
            raise ValueError("no_active_probe")
        response = await events.request("GET", cal.google_id, cal.account_id, probe["id"])
        existing = response.json() if response.status_code == 200 else None
        if existing and existing.get("status") == "cancelled":
            existing = None
        if response.status_code not in (200, 404, 410):
            raise ValueError("test_read_failed")
        if existing and (
            existing.get("summary") != "[тест] проверка обновления расписания"
            or existing.get("extendedProperties", {}).get("private", {}).get("lesha_schedule_probe")
            != probe["marker"]
        ):
            raise ValueError("test_marker_mismatch")
        if action == "seed":
            if not existing:
                body = dict(
                    id=probe["id"],
                    summary="[тест] проверка обновления расписания",
                    start={"dateTime": probe["start"]},
                    end={"dateTime": probe["end"]},
                    extendedProperties={"private": {"lesha_schedule_probe": probe["marker"]}},
                    reminders={"useDefault": False},
                )
                response = await events.request(
                    "POST", cal.google_id, cal.account_id, json=body, params={"sendUpdates": "none"}
                )
                if response.status_code not in (200, 201):
                    raise ValueError("test_create_failed")
            status = "seeded"
        elif action == "move":
            if not existing or existing.get("status") == "cancelled":
                raise ValueError("test_missing")
            start = datetime.fromisoformat(probe["start"]) + timedelta(minutes=30)
            response = await events.request(
                "PATCH",
                cal.google_id,
                cal.account_id,
                probe["id"],
                json={
                    "start": {"dateTime": start.isoformat()},
                    "end": {"dateTime": (start + timedelta(minutes=15)).isoformat()},
                },
                params={"sendUpdates": "none"},
            )
            if response.status_code != 200:
                raise ValueError("test_move_failed")
            status = "moved"
        else:
            if existing and existing.get("status") != "cancelled":
                response = await events.request(
                    "DELETE",
                    cal.google_id,
                    cal.account_id,
                    probe["id"],
                    params={"sendUpdates": "none"},
                )
                if response.status_code not in (204, 404, 410):
                    raise ValueError("test_delete_failed")
            status = "cleaned"
        async with sessions.begin() as s:
            await lock_owner(s, owner.id)
            cal = await s.get(Calendar, cal.id)
            if action == "seed":
                cal.section = "mine"
            if action == "cleanup":
                cal.section, cal.busy, cal.notify_changes = (
                    probe["section"],
                    probe["busy"],
                    probe["notify"],
                )
            row = await s.get(ScheduleState, owner.id)
            data = vault.open_json(row.payload_cipher)
            data["probe"]["status"] = status
            row.payload_cipher = vault.seal_json(data)
            await wake_schedule(s, settings)
        print(
            json.dumps(dict(probe_status=status, scheduler_woken=True, baseline_six_unchanged=True))
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["seed", "move", "cleanup", "audit"])
    try:
        asyncio.run(main(parser.parse_args().action))
    except Exception as exc:
        print("schedule_probe_failed:" + type(exc).__name__)
        raise SystemExit(1) from None
