"""Read-only audit without event content or tokens."""

import asyncio
import json

from app.calendar_sync import JOB_ID
from app.config import Settings
from app.db import EventJob, make_database
from app.security import Vault


async def main():
    settings = Settings()
    engine, sessions = make_database(settings.sql_url)
    try:
        async with sessions() as session:
            job = await session.get(EventJob, JOB_ID)
            data = (
                Vault(settings.token_encryption_key.get_secret_value()).open_json(
                    job.payload_cipher
                )
                if job and job.payload_cipher
                else {}
            )
        print(
            json.dumps(
                dict(
                    enabled=settings.change_notifications_enabled,
                    delivery=data.get("delivery"),
                    pending_changes=len(data.get("pending", {})),
                    calendars={
                        key: dict(
                            events=len(v.get("events", {})),
                            initialized=bool(v.get("token")),
                            paging=bool(v.get("page")),
                            checked_at=v.get("checked_at"),
                            error=v.get("error"),
                        )
                        for key, v in data.get("calendars", {}).items()
                    },
                    notifications=data.get("delivered", []),
                    job=dict(status=job.status, run_at=job.run_at.isoformat(), error=job.last_error)
                    if job
                    else None,
                )
            )
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
