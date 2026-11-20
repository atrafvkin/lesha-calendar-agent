import asyncio
from copy import deepcopy

from sqlalchemy import select, update

from app.db import DraftRevision, EventJob, Owner, WriteOperation, now
from app.event_cards import callback
from app.event_flow import EventFlow
from app.event_queue import Worker
from tests.test_event_flow import click, drain, request, setup
from tests.test_recurring import series
from tests.test_security import incoming


async def recurring_setup(db, proposal):
    series(proposal, weekdays=[2], start_mode="exact", count=4)
    h = await setup(db, proposal)  # The shared harness sets first date to Wednesday 2035-11-21.
    h.settings.recurring_enabled = True
    proposal["date_precision"] = "explicit"
    return h


async def test_series_missing_time_restart_snapshot_and_duplicate(db, proposal):
    h = await recurring_setup(db, proposal)
    proposal.update(start_time=None, exact_start=False)
    msg = incoming(text="каждую среду четыре встречи начиная с 21 ноября 2035")
    await asyncio.gather(*(h.flow.accept(msg) for _ in range(4)))
    await drain(h)
    old = await request(h)
    assert old.status == "awaiting" and old.awaiting_field == "time"
    async with h.sessions.begin() as s:
        (await s.get(Owner, 1234)).timezone = "Europe/Berlin"
    h.flow = EventFlow(h.settings, h.sessions, h.vault)
    h.worker = Worker(h.sessions, h.pipeline)
    await h.flow.accept(incoming(uid=2, text="19:00"))
    await h.flow.accept(incoming(uid=3, callback=callback(old, "cancel")))
    await drain(h)
    req = await request(h)
    assert req.status == "succeeded" and h.events.insert_calls == 1
    assert h.parser.parse.await_count == 1 and req.card_message_id == old.card_message_id
    async with h.sessions() as s:
        op = await s.get(WriteOperation, req.id)
        body = h.vault.open_json(op.payload_cipher)["body"]
        assert body["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=WE;COUNT=4"]
        assert body["start"]["timeZone"] == "Europe/Moscow"
        revisions = list(
            await s.scalars(select(DraftRevision).where(DraftRevision.request_id == req.id))
        )
        assert len(revisions) == 2


async def test_series_full_conflict_set_paging_new_conflict_and_all_actions(db, proposal):
    h = await recurring_setup(db, proposal)
    c = {
        "title": "занято",
        "calendar": "primary",
        "start": "2035-11-28T16:00:00+00:00",
        "end": "2035-11-28T17:00:00+00:00",
        "occurrence": "2035-11-28T16:00:00+00:00",
    }
    h.events.overlaps = [dict(c, key=str(i)) for i in range(9)]
    await h.flow.accept(incoming(text="каждую среду в 19:00 четыре встречи"))
    await drain(h)
    req = await request(h)
    assert req.status == "conflict" and h.events.insert_calls == 0
    revision = req.revision
    await click(h, req, "page.2")
    req = await request(h)
    assert req.revision == revision and h.vault.open_json(req.payload_cipher)["conflict_page"] == 2
    h.events.overlaps.append(dict(c, key="late"))
    await click(h, req, "anyway", uid=3)
    req = await request(h)
    assert req.status == "conflict" and h.events.insert_calls == 0
    await click(h, req, "time", uid=4)
    await h.flow.accept(incoming(uid=5, text="20:30"))
    await drain(h)
    req = await request(h)
    assert h.vault.open_json(req.payload_cipher)["resolved"]["start"].endswith("20:30:00+03:00")
    await click(h, req, "cancel", uid=6)
    assert (await request(h)).status == "cancelled" and h.events.insert_calls == 0
    await h.flow.accept(incoming(uid=7, text="каждую среду в 19:00 четыре встречи"))
    await drain(h)
    req = await request(h)
    await asyncio.gather(
        h.flow.accept(incoming(uid=8, callback=callback(req, "anyway"))),
        h.flow.accept(incoming(uid=9, callback=callback(req, "anyway"))),
    )
    await drain(h)
    assert (await request(h)).status == "succeeded" and h.events.insert_calls == 1
    assert len(h.events.saved) == 1


async def test_series_lost_success_reconciles_one_parent_and_mismatch_stays_uncertain(db, proposal):
    h = await recurring_setup(db, proposal)
    h.events.lost_reply = True
    await h.flow.accept(incoming(text="каждую среду в 19:00 четыре встречи"))
    for _ in range(10):
        async with h.sessions.begin() as s:
            await s.execute(
                update(EventJob).where(EventJob.status == "pending").values(run_at=now())
            )
        await h.worker.tick()
        if (await request(h)).status == "uncertain":
            break
    req = await request(h)
    assert req.status == "uncertain"
    original = deepcopy(h.events.saved)
    for value in h.events.saved.values():
        value["recurrence"] = ["RRULE:FREQ=WEEKLY;BYDAY=WE;COUNT=5"]
    h.worker = Worker(h.sessions, h.pipeline)
    await drain(h)
    assert (await request(h)).status == "uncertain" and h.events.insert_calls == 1
    await h.flow.accept(incoming(uid=2, text="/new другая серия"))
    assert (await request(h)).id == req.id
    h.events.saved = original
    await click(h, await request(h), "reconcile", uid=3)
    assert (await request(h)).status == "succeeded" and h.events.insert_calls == 1


async def test_series_pins_first_date_while_awaiting_calendar_and_expired_start_is_not_shifted(
    db, proposal, monkeypatch
):
    h = await recurring_setup(db, proposal)
    proposal["calendar_id"] = None
    await h.flow.accept(incoming(text="каждую среду с 21 ноября 2035 в 19:00"))
    await drain(h)
    req = await request(h)
    p = h.vault.open_json(req.payload_cipher)
    assert req.awaiting_field == "calendar" and p["series_anchor"]["date"] == "2035-11-21"
    from datetime import datetime

    monkeypatch.setattr(
        "app.event_pipeline.now", lambda: datetime.fromisoformat("2035-11-21T19:01:00+03:00")
    )
    # Preserve a live lease in the simulated future.
    monkeypatch.setattr(
        "app.event_queue.now", lambda: datetime.fromisoformat("2035-11-21T19:01:00+03:00")
    )
    await click(h, req, f"cal.{p['calendars'][0]['id']}")
    req = await request(h)
    assert req.status == "awaiting" and req.awaiting_field == "date" and h.events.insert_calls == 0


async def test_existing_single_payload_without_recurrence_remains_compatible(db, proposal):
    proposal.pop("recurrence", None)
    h = await setup(db, proposal)
    await h.flow.accept(incoming(text="разовая встреча"))
    await drain(h)
    req = await request(h)
    assert req.status == "succeeded"
    async with h.sessions() as s:
        op = await s.get(WriteOperation, req.id)
        assert "recurrence" not in h.vault.open_json(op.payload_cipher)["body"]
