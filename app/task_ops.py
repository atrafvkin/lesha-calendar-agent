"""Task status or explicit list selection for the connected owner. No task content in stdout."""

import argparse
import asyncio
import json

from sqlalchemy import select

from app.config import Settings
from app.db import EventJob, GoogleConnection, TaskAccess, lock_owner, make_database
from app.google import GoogleService
from app.google_tasks import access_token, task_lists
from app.schedule import wake_schedule
from app.security import Vault
from app.task_menu import set_selected


async def main(select_list=None):
    settings = Settings()
    engine, sessions = make_database(settings.sql_url)
    vault = Vault(settings.token_encryption_key.get_secret_value())
    try:
        owner = settings.owner_telegram_id
        candidate = None
        if select_list:
            async with sessions() as s:
                conn = await s.get(GoogleConnection, owner)
                original = (
                    await s.get(TaskAccess, (owner, conn.account_calendar_id)) if conn else None
                )
            if not original:
                raise SystemExit("tasks grant required")
            token = await access_token(original, GoogleService(settings, vault), sessions)
            matches = [i["id"] for i in await task_lists(token) if i["title"] == select_list]
            if len(matches) != 1:
                raise SystemExit("task list name missing or ambiguous")
            candidate = matches[0]
        async with sessions.begin() as s:
            await lock_owner(s, owner)
            conn = await s.get(GoogleConnection, owner)
            row = (
                await s.get(TaskAccess, (owner, conn.account_calendar_id), with_for_update=True)
                if conn
                else None
            )
            if candidate:
                if (
                    not row
                    or row.account_id != original.account_id
                    or row.refresh_cipher != original.refresh_cipher
                ):
                    raise SystemExit("tasks connection changed")
                if set_selected(row, vault, candidate, True):
                    row.menu_cipher = None
                    await wake_schedule(s, settings)
            job = await s.scalar(
                select(EventJob)
                .where(EventJob.kind == "task_rollover")
                .order_by(EventJob.run_at.desc())
                .limit(1)
            )
            print(
                json.dumps(
                    dict(
                        mode=settings.event_write_mode,
                        connected=row is not None,
                        selected=len(vault.open_json(row.lists_cipher)) if row else 0,
                        rollover=bool(row and row.rollover_enabled and row.write_granted),
                        last_job={
                            "state": job.status,
                            "at": job.run_at.isoformat(),
                            "error": job.last_error,
                        }
                        if job
                        else None,
                    )
                )
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--select-list")
    asyncio.run(main(parser.parse_args().select_list))
