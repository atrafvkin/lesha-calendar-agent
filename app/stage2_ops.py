"""Explicit operator diagnostics and cleanup of recorded, marked test events only."""

import argparse
import asyncio
import json

from sqlalchemy import select

from app.config import Settings
from app.db import Calendar, EventRequest, WriteOperation, lock_owner, make_database
from app.google import GoogleService
from app.google_events import TEST_TITLE, GoogleEvents, confirmed_result
from app.security import Vault
from app.verify_connection import preferences_hash

BASELINE = "a4adce9776279839d0fd01ead1fa16ff0bf9ca0331a9d47fe9efefc993f82b2a"


async def main(action):
    settings = Settings()
    engine, sessions = make_database(settings.sql_url)
    vault = Vault(settings.token_encryption_key.get_secret_value())
    events = GoogleEvents(settings, sessions, GoogleService(settings, vault), vault)
    try:
        async with sessions.begin() as s:
            await lock_owner(s, settings.owner_telegram_id)
            rows = list(
                await s.scalars(
                    select(Calendar)
                    .where(Calendar.owner_id == settings.owner_telegram_id)
                    .order_by(Calendar.id)
                )
            )
            tests = [c for c in rows if c.title.strip().casefold() == TEST_TITLE]
            legacy = [c for c in rows if c not in tests]
            if len(tests) != 1 or len(legacy) != 6 or preferences_hash(legacy) != BASELINE:
                raise RuntimeError("baseline_or_test_calendar_mismatch")
            test = tests[0]
            if not test.available or test.access_role != "owner":
                raise RuntimeError("test_calendar_not_writable")
            if action in ("busy-on", "busy-off"):
                test.busy = action == "busy-on"
            requests = list(
                await s.scalars(
                    select(EventRequest).order_by(EventRequest.created_at.desc()).limit(12)
                )
            )
            operations = list(await s.scalars(select(WriteOperation)))
            report = {
                "mode": settings.event_write_mode,
                "baseline_six_unchanged": True,
                "test_calendar_id": test.id,
                "test_busy": test.busy,
                "notifications": sum(c.notify_changes for c in rows),
                "requests": [
                    {
                        "id": r.id[:8],
                        "status": r.status,
                        "revision": r.revision,
                        "card_id": r.card_message_id,
                        "model_calls": r.parse_calls,
                    }
                    for r in requests
                ],
            }
            test_google_id = test.google_id
        if action == "cleanup":
            if settings.event_write_mode != "test":
                raise RuntimeError("cleanup_requires_test_mode")
            deleted = 0
            for op in operations:
                if op.status == "test_cleaned":
                    continue
                data = vault.open_json(op.payload_cipher)
                if data["google_id"] != test_google_id or not data["body"][
                    "summary"
                ].casefold().startswith("[тест]"):
                    continue
                async with sessions() as s:
                    req = await s.get(EventRequest, op.request_id)
                    if not req or vault.open_json(req.payload_cipher).get("write_mode") != "test":
                        raise RuntimeError("not_a_recorded_test_request")
                result = await events.get(data)
                if result:
                    confirmed_result(result, data, op.request_id)
                    response = await events.request(
                        "DELETE",
                        test_google_id,
                        data["account"],
                        op.event_id,
                        params={"sendUpdates": "none"},
                    )
                    if response.status_code not in (204, 404, 410):
                        raise RuntimeError("cleanup_failed")
                    deleted += 1
                async with sessions.begin() as s:
                    (await s.get(WriteOperation, op.request_id)).status = "test_cleaned"
            report["test_events_deleted"] = deleted
        print(json.dumps(report), flush=True)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=["status", "busy-on", "busy-off", "cleanup"], nargs="?", default="status"
    )
    args = parser.parse_args()
    try:
        asyncio.run(main(args.action))
    except Exception as exc:
        print("stage2_check_failed:" + type(exc).__name__, flush=True)
        raise SystemExit(1) from None
