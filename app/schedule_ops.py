"""Read-only runtime evidence; no calendar content, credentials or Telegram sends."""

import asyncio
import json

from app.config import Settings
from app.db import EventJob, Owner, ScheduleState, make_database, now
from app.schedule import JOB_ID, next_schedule_tick
from app.security import Vault


async def main():
    settings = Settings()
    engine, sessions = make_database(settings.sql_url)
    try:
        async with sessions() as s:
            owner = await s.get(Owner, settings.owner_telegram_id)
            row = await s.get(ScheduleState, owner.id)
            job = await s.get(EventJob, JOB_ID)
        data = (
            Vault(settings.token_encryption_key.get_secret_value()).open_json(row.payload_cipher)
            if row
            else {}
        )
        print(
            json.dumps(
                {
                    "enabled": settings.schedule_enabled,
                    "sync_enabled": settings.calendar_sync_enabled,
                    "mode": settings.event_write_mode,
                    "timezone": owner.timezone,
                    "date": data.get("date"),
                    "morning_date": data.get("morning_date"),
                    "delivery": data.get("delivery"),
                    "message_id": data.get("message_id"),
                    "last_success_at": data.get("last_success_at"),
                    "last_checked_at": data.get("last_checked_at"),
                    "unavailable_sections": data.get("unavailable"),
                    "error": data.get("error"),
                    "retired": [
                        {"id": r["id"], "status": r["status"]} for r in data.get("retired", [])
                    ],
                    "analyses": data.get("analyses", {}),
                    "job": {
                        "status": job.status,
                        "run_at": job.run_at.isoformat(),
                        "attempts": job.attempts,
                        "last_error": job.last_error,
                    }
                    if job
                    else None,
                    "next_tick": next_schedule_tick(
                        now(), owner.timezone, settings.calendar_sync_enabled
                    ).isoformat(),
                }
            )
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
