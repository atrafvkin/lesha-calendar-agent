"""Postgres leases; external requests never hold the owner's transaction lock."""

import asyncio
import logging
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert

from app.db import EventJob, EventRequest, lock_owner, now

log = logging.getLogger("lesha")


async def enqueue(session, request, kind="work"):
    key = (
        f"{request.id}:{kind}"
        if kind in ("card", "cleanup")
        else f"{request.id}:{request.revision}:{kind}"
    )
    await session.execute(
        insert(EventJob)
        .values(
            id=key,
            request_id=request.id,
            revision=request.revision,
            kind=kind,
            status="pending",
            attempts=0,
            run_at=now(),
        )
        .on_conflict_do_nothing()
    )
    if kind in ("card", "cleanup"):
        job = await session.get(EventJob, key, with_for_update=True)
        if job.status == "done":
            job.status, job.run_at, job.attempts = "pending", now(), 0


async def notice(session, vault, update_id, owner_id, template, callback_id=None, request=None):
    await session.execute(
        insert(EventJob)
        .values(
            id=f"notice:{update_id}",
            request_id=request.id if request else None,
            kind="notice",
            revision=1,
            payload_cipher=vault.seal_json(
                {
                    "owner_id": owner_id,
                    "template": template,
                    "callback_id": callback_id,
                }
            ),
            status="pending",
            attempts=0,
            run_at=now(),
        )
        .on_conflict_do_nothing()
    )


class Worker:
    def __init__(self, sessions, handler):
        self.sessions, self.handler = sessions, handler

    async def claim(self):
        async with self.sessions.begin() as s:
            settings = getattr(self.handler, "settings", None)
            if settings and settings.schedule_enabled:
                # During a rolling upgrade an old worker may consume an unknown job kind.
                # Repair a finished/missing perpetual job without waking a running lease.
                await s.execute(
                    insert(EventJob)
                    .values(
                        id="schedule:owner",
                        kind="schedule",
                        revision=1,
                        status="pending",
                        attempts=0,
                        run_at=now(),
                    )
                    .on_conflict_do_nothing()
                )
                await s.execute(
                    update(EventJob)
                    .where(
                        EventJob.id == "schedule:owner",
                        EventJob.status == "done",
                    )
                    .values(status="pending", run_at=now(), revision=EventJob.revision + 1)
                )
            job = await s.scalar(
                select(EventJob)
                .where(
                    EventJob.kind.in_(
                        (
                            "work",
                            "timer",
                            "mutation",
                            "card",
                            "notice",
                            "cleanup",
                            "voice",
                            "image",
                            "schedule",
                            "calendar_sync",
                            "task_rollover",
                            "document",
                        )
                    ),
                    EventJob.run_at <= now(),
                    or_(
                        EventJob.status == "pending",
                        (EventJob.status == "running") & (EventJob.lease_until < now()),
                    ),
                )
                .order_by(EventJob.run_at, EventJob.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if job is None:
                return None
            job.status, job.lease_token = "running", uuid4().hex
            job.lease_until, job.attempts = now() + timedelta(seconds=120), job.attempts + 1
            return job

    async def tick(self):
        job = await self.claim()
        if job is None:
            return False
        try:
            async with asyncio.timeout(85):
                if (job.kind == "work" and job.attempts > 6) or (
                    job.kind in ("voice", "image", "document") and job.attempts > 3
                ):
                    await self.handler.exhausted(job)
                    repeat = False
                else:
                    repeat = await self.handler(job)
            error = None
        except asyncio.CancelledError:
            raise  # Lease expiry, including a crash, safely recovers the job.
        except Exception as exc:
            error, repeat = type(exc).__name__, True
            log.warning("event job failed: %s", error)
        async with self.sessions.begin() as s:
            if job.kind in ("card", "cleanup"):
                await lock_owner(s, self.handler.settings.owner_telegram_id)
                req = await s.get(EventRequest, job.request_id)
                if job.kind == "card":
                    repeat = repeat or bool(req and req.card_version > req.delivered_version)
                elif req and req.status in ("succeeded", "cancelled", "deleted"):
                    dialog = self.handler.vault.open_json(req.payload_cipher).get("dialog", {})
                    # A late delivery can append an ID while this cleanup is running.
                    # Recheck under the same owner lock used to enqueue it.
                    repeat = repeat or bool(
                        dialog.get("final_message_id")
                        and any(
                            item["cleanup"] == "pending"
                            and item["role"] != "final"
                            and int(key) != dialog["final_message_id"]
                            for key, item in dialog.get("messages", {}).items()
                        )
                    )
            saved = await s.get(EventJob, job.id, with_for_update=True)
            if saved.lease_token != job.lease_token:
                return True
            if job.kind in ("schedule", "calendar_sync") and saved.revision != job.revision:
                repeat = now()
            saved.status = "pending" if repeat else "done"
            saved.run_at = (
                repeat
                if isinstance(repeat, datetime)
                else now() + timedelta(seconds=min(60, 2 ** min(saved.attempts, 6)))
            )
            if isinstance(repeat, datetime):
                saved.attempts = max(0, saved.attempts - 1)  # Album wait is not an API attempt.
            saved.last_error = error
            saved.lease_until, saved.lease_token = None, None
        return True

    async def run(self):
        while True:
            try:
                if not await self.tick():
                    await asyncio.sleep(0.4)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("event worker unavailable: %s", type(exc).__name__)
                await asyncio.sleep(2)
