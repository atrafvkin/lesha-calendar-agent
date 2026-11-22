"""Read-only final evidence. Counts and settings only; no source text or credentials."""

import asyncio
import json
from collections import Counter
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.config import Settings
from app.db import (
    Calendar,
    EventJob,
    EventRequest,
    Owner,
    ScheduleState,
    WriteOperation,
    make_database,
    now,
)
from app.images import TEMP_DIR as IMAGE_DIR
from app.pdfs import TEMP_DIR as PDF_DIR
from app.security import Vault
from app.stage2_ops import BASELINE
from app.verify_connection import preferences_hash
from app.voice import TEMP_DIR as VOICE_DIR


async def main():
    settings = Settings()
    engine, sessions = make_database(settings.sql_url)
    vault = Vault(settings.token_encryption_key.get_secret_value())
    try:
        async with sessions() as s:
            owner = await s.get(Owner, settings.owner_telegram_id)
            calendars = list(await s.scalars(select(Calendar).order_by(Calendar.id)))
            requests = list(await s.scalars(select(EventRequest)))
            operations = list(await s.scalars(select(WriteOperation)))
            jobs = list(await s.scalars(select(EventJob).where(EventJob.status != "done")))
            schedule = await s.get(ScheduleState, owner.id)
        data = vault.open_json(schedule.payload_cipher) if schedule else {}
        cleanup, finals = Counter(), Counter()
        for req in requests:
            if req.status not in ("succeeded", "cancelled"):
                continue
            dialog = vault.open_json(req.payload_cipher).get("dialog", {})
            for item in dialog.get("messages", {}).values():
                cleanup[item["cleanup"]] += 1
                if item["role"] == "final":
                    finals[item["cleanup"]] += 1
        stamp = now().astimezone(ZoneInfo(owner.timezone))
        morning = stamp.replace(hour=7, minute=0, second=0, microsecond=0)
        if stamp >= morning:
            morning += timedelta(days=1)
        test = next(c for c in calendars if c.id == settings.test_calendar_id)
        working = [c for c in calendars if c.id != test.id]
        print(
            json.dumps(
                dict(
                    checked_at=now().isoformat(),
                    mode=settings.event_write_mode,
                    flags={
                        name: getattr(settings, name)
                        for name in (
                            "voice_enabled",
                            "image_enabled",
                            "recurring_enabled",
                            "pdf_enabled",
                            "url_enabled",
                            "schedule_enabled",
                            "calendar_sync_enabled",
                            "change_notifications_enabled",
                            "url_probe_enabled",
                        )
                    },
                    timezone=owner.timezone,
                    next_morning=morning.isoformat(),
                    schedule_message_id=data.get("message_id"),
                    schedule_delivery=data.get("delivery"),
                    schedule_last_success=data.get("last_success_at"),
                    schedule_unavailable=data.get("unavailable"),
                    active_requests=sum(
                        r.status not in ("succeeded", "cancelled", "unsupported") for r in requests
                    ),
                    operations=dict(Counter(op.status for op in operations)),
                    cleanup=dict(cleanup),
                    final_confirmations=dict(finals),
                    jobs=[
                        dict(
                            kind=j.kind,
                            status=j.status,
                            error=j.last_error,
                            overdue_seconds=max(0, int((now() - j.run_at).total_seconds())),
                        )
                        for j in jobs
                    ],
                    working_calendars=len(working),
                    working_preferences_match=preferences_hash(working) == BASELINE,
                    all_preferences_hash=preferences_hash(calendars),
                    test_calendar=dict(
                        section=test.section, busy=test.busy, notify=test.notify_changes
                    ),
                    temporary_files={
                        name: len(list(path.glob("*"))) if path.exists() else 0
                        for name, path in (
                            ("pdf", PDF_DIR),
                            ("image", IMAGE_DIR),
                            ("voice", VOICE_DIR),
                        )
                    },
                )
            )
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
