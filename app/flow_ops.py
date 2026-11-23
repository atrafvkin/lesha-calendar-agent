"""Narrow operator migration/audit; never exposes secrets or event content."""

import argparse
import asyncio
import hashlib
import json

from sqlalchemy import select, text

from app.calendar_choice import ensure_default_calendar
from app.calendar_sync import wake_sync
from app.config import Settings
from app.db import (
    Calendar,
    CalendarMutation,
    EventRequest,
    Owner,
    UnreadItem,
    lock_owner,
    make_database,
)
from app.schedule import wake_schedule


def roles(rows):
    return hashlib.sha256(
        json.dumps(
            [
                [c.id, c.google_id, c.account_id, c.section, c.busy, c.purpose, c.access_role]
                for c in rows
            ],
            ensure_ascii=False,
            sort_keys=True,
        ).encode()
    ).hexdigest()


async def main(action):
    settings = Settings()
    engine, sessions = make_database(settings.sql_url)
    try:
        async with sessions.begin() as session:
            await lock_owner(session, settings.owner_telegram_id)
            owner = await session.get(Owner, settings.owner_telegram_id)
            rows = list(
                await session.scalars(
                    select(Calendar).where(Calendar.owner_id == owner.id).order_by(Calendar.id)
                )
            )
            before = roles(rows)
            if action == "enable-notifications":
                for cal in rows:
                    cal.notify_changes = (
                        cal.section in ("mine", "olya", "household")
                        and cal.id != settings.test_calendar_id
                    )
                await ensure_default_calendar(session, owner, settings.profile)
                await wake_sync(session, settings)
                await wake_schedule(session, settings)
            await session.flush()
            assert before == roles(rows)
            preferred = next((c for c in rows if c.id == owner.default_calendar_id), None)
            items = list(
                await session.scalars(select(UnreadItem).where(UnreadItem.owner_id == owner.id))
            )
            requests = list(
                await session.scalars(
                    select(EventRequest).where(
                        EventRequest.owner_id == owner.id,
                        EventRequest.status.not_in(
                            ("succeeded", "cancelled", "unsupported", "deleted")
                        ),
                    )
                )
            )
            mutations = list(
                await session.scalars(
                    select(CalendarMutation).where(
                        CalendarMutation.status.not_in(("done", "rejected"))
                    )
                )
            )
            print(
                json.dumps(
                    dict(
                        migration=await session.scalar(
                            text("select version_num from alembic_version")
                        ),
                        default_id=owner.default_calendar_id,
                        default_title=preferred.title if preferred else None,
                        roles_unchanged=True,
                        roles_hash=roles(rows),
                        calendars=[
                            dict(
                                id=c.id,
                                section=c.section,
                                busy=c.busy,
                                notify=c.notify_changes,
                                available=c.available,
                            )
                            for c in rows
                        ],
                        unread=sum(i.read_at is None for i in items),
                        uncertain=sum(i.delivery == "uncertain" for i in items),
                        mode=settings.event_write_mode,
                        pending_enabled=settings.pending_enabled,
                        active_dialog=bool(owner.active_request_id),
                        request_statuses={
                            status: sum(r.status == status for r in requests)
                            for status in sorted({r.status for r in requests})
                        },
                        unresolved_mutations=len(mutations),
                    ),
                    ensure_ascii=False,
                )
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=["audit", "enable-notifications"], default="audit", nargs="?"
    )
    asyncio.run(main(parser.parse_args().action))
