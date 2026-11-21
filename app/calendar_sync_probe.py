"""Explicit live probe confined to a saved marked test event and test notify flag."""

import argparse
import asyncio
import json
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select

from app.calendar_sync import JOB_ID, wake_sync
from app.config import Settings
from app.db import Calendar, EventJob, ScheduleState, lock_owner, make_database, now
from app.google import GoogleService
from app.google_events import TEST_TITLE, GoogleEvents
from app.security import Vault
from app.stage2_ops import BASELINE
from app.verify_connection import preferences_hash

TITLE = "[тест] проверка уведомлений"


async def main(action):
    cfg = Settings()
    engine, sessions = make_database(cfg.sql_url)
    vault = Vault(cfg.token_encryption_key.get_secret_value())
    api = GoogleEvents(cfg, sessions, GoogleService(cfg, vault), vault)
    try:
        async with sessions() as s:
            calendars = list(await s.scalars(select(Calendar).order_by(Calendar.id)))
            cal = next(c for c in calendars if c.id == cfg.test_calendar_id)
            row = await s.get(ScheduleState, cfg.owner_telegram_id)
            state = vault.open_json(row.payload_cipher)
            job = await s.get(EventJob, JOB_ID)
            sync = vault.open_json(job.payload_cipher) if job and job.payload_cipher else {}
        if (
            cal.title.strip().casefold() != TEST_TITLE
            or preferences_hash([c for c in calendars if c.id != cal.id]) != BASELINE
        ):
            raise ValueError("test_calendar_or_baseline_mismatch")
        if not cfg.change_notifications_enabled:
            raise ValueError("notifications_disabled")
        probe = state.get("sync_probe")
        if action == "prepare" and not probe:
            probe = dict(
                id=uuid4().hex,
                marker=uuid4().hex,
                notify=cal.notify_changes,
                start=(now() + timedelta(days=10)).replace(second=0, microsecond=0).isoformat(),
                status="prepared",
            )
            async with sessions.begin() as s:
                await lock_owner(s, cfg.owner_telegram_id)
                row = await s.get(ScheduleState, cfg.owner_telegram_id)
                data = vault.open_json(row.payload_cipher)
                data["sync_probe"] = probe
                row.payload_cipher = vault.seal_json(data)
        if not probe or probe["status"] == "cleaned":
            raise ValueError("no_active_probe")
        if action in ("seed", "move", "delete", "restore"):
            response = await api.request("GET", cal.google_id, cal.account_id, probe["id"])
            existing = response.json() if response.status_code == 200 else None
            if response.status_code not in (200, 404, 410):
                raise ValueError("read_failed")
            if existing and existing.get("status") != "cancelled":
                if (
                    existing.get("summary") != TITLE
                    or existing.get("extendedProperties", {})
                    .get("private", {})
                    .get("lesha_sync_probe")
                    != probe["marker"]
                ):
                    raise ValueError("marker_mismatch")
            else:
                existing = None
            from datetime import datetime

            start = datetime.fromisoformat(probe["start"])
            if action == "seed":
                if not sync.get("calendars", {}).get(str(cal.id), {}).get("token"):
                    raise ValueError("baseline_not_ready")
                if not existing:
                    response = await api.request(
                        "POST",
                        cal.google_id,
                        cal.account_id,
                        json=dict(
                            id=probe["id"],
                            summary=TITLE,
                            start={"dateTime": start.isoformat()},
                            end={"dateTime": (start + timedelta(minutes=15)).isoformat()},
                            extendedProperties={"private": {"lesha_sync_probe": probe["marker"]}},
                            reminders={"useDefault": False},
                        ),
                        params={"sendUpdates": "none"},
                    )
                    if response.status_code not in (200, 201):
                        raise ValueError("create_failed")
            elif action == "move":
                if not existing:
                    raise ValueError("event_missing")
                start += timedelta(minutes=30)
                response = await api.request(
                    "PATCH",
                    cal.google_id,
                    cal.account_id,
                    probe["id"],
                    json=dict(
                        start={"dateTime": start.isoformat()},
                        end={"dateTime": (start + timedelta(minutes=15)).isoformat()},
                    ),
                    params={"sendUpdates": "none"},
                )
                if response.status_code != 200:
                    raise ValueError("move_failed")
            elif action == "delete" and existing:
                response = await api.request(
                    "DELETE",
                    cal.google_id,
                    cal.account_id,
                    probe["id"],
                    params={"sendUpdates": "none"},
                )
                if response.status_code not in (204, 404, 410):
                    raise ValueError("delete_failed")
            elif action == "restore" and existing:
                raise ValueError("delete_probe_first")
        async with sessions.begin() as s:
            await lock_owner(s, cfg.owner_telegram_id)
            row = await s.get(ScheduleState, cfg.owner_telegram_id)
            data = vault.open_json(row.payload_cipher)
            data["sync_probe"]["status"] = "cleaned" if action == "restore" else action
            row.payload_cipher = vault.seal_json(data)
            saved = await s.get(Calendar, cal.id)
            if action == "prepare":
                saved.notify_changes = True
            elif action == "restore":
                saved.notify_changes = probe["notify"]
            await wake_sync(s, cfg)
        print(json.dumps(dict(action=action, baseline_six_unchanged=True, calendar_id=cal.id)))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "seed", "move", "delete", "restore"])
    asyncio.run(main(parser.parse_args().action))
