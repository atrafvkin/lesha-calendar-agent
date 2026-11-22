"""Versioned ready proposals. The promised hour starts at delivery acknowledgement."""

from datetime import datetime, timedelta

from sqlalchemy import select, text

from app.db import CalendarMutation, EventJob, EventRequest, Owner, WriteOperation, now
from app.event_queue import enqueue


def readiness(start, stamp):
    delta = datetime.fromisoformat(start) - stamp
    if delta <= timedelta(0):
        return "past"
    return "immediate" if delta <= timedelta(hours=1) else "timer"


async def release_dialog(session, request):
    owner = await session.get(Owner, request.owner_id)
    if owner.active_request_id == request.id:
        owner.active_request_id = None


async def write_lock(session, owner_id):
    # Independent of lock_owner: token refresh needs the ordinary owner lock.
    return await session.scalar(text("select pg_try_advisory_xact_lock(:key)"), {"key": -owner_id})


async def other_unknown_write(session, request):
    mutation = await session.scalar(
        select(CalendarMutation.id)
        .join(EventRequest, EventRequest.id == CalendarMutation.request_id)
        .where(
            EventRequest.owner_id == request.owner_id,
            EventRequest.id != request.id,
            CalendarMutation.status.not_in(("rejected", "done")),
        )
        .limit(1)
    )
    return mutation or await session.scalar(
        select(WriteOperation.request_id)
        .join(EventRequest, EventRequest.id == WriteOperation.request_id)
        .where(
            EventRequest.owner_id == request.owner_id,
            EventRequest.id != request.id,
            WriteOperation.status.not_in(("rejected", "succeeded", "test_cleaned")),
        )
        .limit(1)
    )


async def arm(session, request, payload, delivered_at):
    ready = payload.get("ready", {})
    if request.status != "ready" or ready.get("revision") != request.revision:
        return
    deadline = (
        datetime.fromisoformat(ready["deadline"])
        if ready.get("deadline")
        else delivered_at + timedelta(hours=1)
    )
    ready["deadline"] = deadline.isoformat()
    ready.setdefault("acknowledged_at", delivered_at.isoformat())
    await enqueue(session, request, "timer")
    job = await session.get(EventJob, f"{request.id}:{request.revision}:timer")
    job.run_at = deadline


class Pending:
    def __init__(self, pipeline, clock=now):
        self.pipe, self.clock = pipeline, clock

    async def hold(self, job, req, payload, draft, selected):
        """Called only after fresh rights/time/availability validation, before write intent."""
        if not self.pipe.settings.pending_enabled:
            return False
        if payload.get("write_authorized_revision") == req.revision:
            return False
        mode = readiness(draft["start"], self.clock())
        if mode != "timer":
            return False

        async def save(session, row, data):
            row.status = "ready"
            row.awaiting_field = None
            data.update(
                resolved=draft,
                calendar_title=selected["title"],
                ready=dict(revision=row.revision, deadline=None, mode="timer"),
            )
            await release_dialog(session, row)
            row.card_version += 1
            await enqueue(session, row, "card")

        await self.pipe.mutate(job, save)
        return True

    async def __call__(self, job):
        req, payload = await self.pipe.snapshot(job)
        if req is None or req.status != "ready":
            return False
        ready = payload.get("ready", {})
        if ready.get("revision") != req.revision or not ready.get("deadline"):
            return False
        deadline = datetime.fromisoformat(ready["deadline"])
        if self.clock() < deadline:
            return deadline

        async def fire(session, row, data):
            if row.status != "ready" or row.revision != ready["revision"]:
                return
            row.revision += 1
            row.status = "checking"
            data["write_authorized_revision"] = row.revision
            data["ready"]["fired_at"] = self.clock().isoformat()
            await enqueue(session, row)

        await self.pipe.mutate(job, fire)
        return False
