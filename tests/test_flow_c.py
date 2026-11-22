from datetime import UTC, datetime, timedelta

import pytest

from app.pending import readiness


@pytest.mark.parametrize(
    "seconds,expected",
    [(-1, "past"), (0, "past"), (1, "immediate"), (3600, "immediate"), (3601, "timer")],
)
def test_readiness_boundary(seconds, expected):
    stamp = datetime(2026, 11, 22, 9, tzinfo=UTC)
    assert readiness((stamp + timedelta(seconds=seconds)).isoformat(), stamp) == expected


async def settle(h, limit=50):
    from sqlalchemy import update

    from app.db import EventJob, now

    for _ in range(limit):
        async with h.sessions.begin() as s:
            await s.execute(
                update(EventJob)
                .where(EventJob.status == "pending", EventJob.kind != "timer")
                .values(run_at=now())
            )
        if not await h.worker.tick():
            return
    raise AssertionError("queue did not settle")


async def setup_new(db, proposal):
    from tests.test_dialog import dialog_setup

    h = await dialog_setup(db, proposal)
    h.settings.pending_enabled = True
    return h


async def click_new(h, req, action, uid):
    from app.event_cards import callback
    from tests.test_dialog import message

    await h.flow.accept(
        message(uid, "", callback=callback(req, action), message_id=req.card_message_id)
    )
    await settle(h)


async def test_independent_ready_requests_and_timer_survive_restart(db, proposal):
    from sqlalchemy import select, update

    from app.db import EventJob, EventRequest, Owner, now
    from app.event_pipeline import EventPipeline
    from app.event_queue import Worker
    from tests.test_dialog import message
    from tests.test_event_flow import request

    h = await setup_new(db, proposal)
    await h.flow.accept(message(1, "встреча 21 ноября 2035 в 15:30"))
    await settle(h)
    first = await request(h)
    data = h.vault.open_json(first.payload_cipher)
    assert first.status == "ready" and h.events.insert_calls == 0
    deadline = datetime.fromisoformat(data["ready"]["deadline"])
    acknowledgement = datetime.fromisoformat(data["ready"]["acknowledged_at"])
    assert deadline - acknowledgement == timedelta(hours=1)
    async with h.sessions() as s:
        assert (await s.get(Owner, 1234)).active_request_id is None
    await h.flow.accept(message(2, "другая встреча 21 ноября 2035 в 15:30"))
    await settle(h)
    second = await request(h)
    assert second.id != first.id and second.status == "ready"
    await click_new(h, second, "edit", 3)
    async with h.sessions() as s:
        assert (await s.get(Owner, 1234)).active_request_id == second.id
    h.pipeline = EventPipeline(h.settings, h.sessions, h.vault, h.bot, h.parser, h.events)
    h.pipeline.pending.clock = lambda: deadline + timedelta(seconds=1)
    h.worker = Worker(h.sessions, h.pipeline)
    async with h.sessions.begin() as s:
        await s.execute(
            update(EventJob)
            .where(EventJob.request_id == first.id, EventJob.kind == "timer")
            .values(run_at=now())
        )
    await settle(h)
    async with h.sessions() as s:
        assert (await s.get(EventRequest, first.id)).status == "succeeded"
        assert (await s.get(EventRequest, second.id)).status == "awaiting"
        assert (await s.get(Owner, 1234)).active_request_id == second.id
        assert len(list(await s.scalars(select(EventRequest)))) == 2
    assert h.events.insert_calls == 1


async def test_new_suspends_incomplete_and_resume_restores_it(db, proposal):
    from app.db import Owner
    from tests.test_dialog import message
    from tests.test_event_flow import request

    proposal.update(start_time=None, exact_start=False)
    h = await setup_new(db, proposal)
    await h.flow.accept(message(1, "встреча 21 ноября 2035"))
    await settle(h)
    first = await request(h)
    assert first.status == "awaiting"
    await h.flow.accept(message(2, "/new"))
    await settle(h)
    async with h.sessions() as s:
        assert (await s.get(Owner, 1234)).active_request_id is None
    await click_new(h, first, "resume", 3)
    async with h.sessions() as s:
        assert (await s.get(Owner, 1234)).active_request_id == first.id
    await h.flow.accept(message(4, "15:30"))
    await settle(h)
    assert (await request(h)).status == "ready"
    assert h.parser.parse.await_count == 1


async def test_unknown_ready_delivery_has_no_timer_or_write(db, proposal):
    from sqlalchemy import select

    from app.db import EventJob
    from tests.test_dialog import message
    from tests.test_event_flow import request

    h = await setup_new(db, proposal)
    h.bot.send_message.side_effect = TimeoutError()
    await h.flow.accept(message(1, "встреча 21 ноября 2035 в 15:30"))
    await settle(h)
    row = await request(h)
    data = h.vault.open_json(row.payload_cipher)
    assert row.status == "ready" and data["outbox"]["state"] == "unknown"
    assert data["ready"]["deadline"] is None
    async with h.sessions() as s:
        assert not list(await s.scalars(select(EventJob).where(EventJob.kind == "timer")))
    assert h.events.insert_calls == 0 and h.bot.send_message.await_count == 1


async def test_timer_rechecks_new_conflict_and_old_button_is_stale(db, proposal):
    from sqlalchemy import update

    from app.db import EventJob, now
    from tests.test_dialog import message
    from tests.test_event_flow import request

    h = await setup_new(db, proposal)
    await h.flow.accept(message(1, "встреча"))
    await settle(h)
    ready = await request(h)
    p = h.vault.open_json(ready.payload_cipher)
    h.events.overlaps = [
        dict(
            key="new",
            title="новая занятость",
            calendar="мой",
            start=p["resolved"]["start"],
            end=p["resolved"]["end"],
        )
    ]
    h.pipeline.pending.clock = lambda: (
        datetime.fromisoformat(p["ready"]["deadline"]) + timedelta(seconds=1)
    )
    async with h.sessions.begin() as s:
        await s.execute(update(EventJob).where(EventJob.kind == "timer").values(run_at=now()))
    await settle(h)
    assert (await request(h)).status == "conflict"
    assert h.events.insert_calls == 0
    await click_new(h, ready, "add_now", 2)
    assert (await request(h)).status == "conflict" and h.events.insert_calls == 0


async def test_immediate_ready_does_not_wait_for_timer(db, proposal):
    from app.db import now
    from tests.test_dialog import message
    from tests.test_event_flow import request

    h = await setup_new(db, proposal)
    start = (now() + timedelta(minutes=30)).astimezone(
        __import__("zoneinfo").ZoneInfo("Europe/Moscow")
    )
    proposal.update(
        date=start.date().isoformat(),
        start_time=start.strftime("%H:%M"),
        end_time=None,
        end_date=None,
    )
    await h.flow.accept(message(1, "ближайшая встреча"))
    await settle(h)
    assert (await request(h)).status == "succeeded" and h.events.insert_calls == 1


async def test_cancel_only_its_timer_and_no_gpt_for_simple_answer(db, proposal):
    from app.db import EventRequest
    from tests.test_dialog import message
    from tests.test_event_flow import request

    h = await setup_new(db, proposal)
    await h.flow.accept(message(1, "первая"))
    await settle(h)
    first = await request(h)
    await h.flow.accept(message(2, "вторая"))
    await settle(h)
    second = await request(h)
    await click_new(h, first, "cancel", 3)
    async with h.sessions() as s:
        assert (await s.get(EventRequest, first.id)).status == "cancelled"
        assert (await s.get(EventRequest, second.id)).status == "ready"
    assert h.events.insert_calls == 0


async def test_ambiguous_selection_does_not_touch_unselected_timer(db, proposal):
    from app.db import EventRequest, Owner, TelegramUpdate
    from app.pending_ui import render
    from tests.test_dialog import message
    from tests.test_event_flow import request

    h = await setup_new(db, proposal)
    await h.flow.accept(message(1, "первая"))
    await settle(h)
    first = await request(h)
    deadline = h.vault.open_json(first.payload_cipher)["ready"]["deadline"]
    await h.flow.accept(message(2, "вторая"))
    await settle(h)
    second = await request(h)
    await h.flow.accept(message(3, "перенеси её на 17:00"))
    await settle(h)
    async with h.sessions.begin() as s:
        recorded = await s.get(TelegramUpdate, 3)
        assert h.vault.open_json(recorded.response_cipher)["selector"]["consumed"] is False
        owner = await s.get(Owner, 1234)
        await render(s, owner, f"p:choose:3:{second.id}", h.vault, h.settings)
    async with h.sessions() as s:
        a = await s.get(EventRequest, first.id)
        b = await s.get(EventRequest, second.id)
        assert (
            a.status == "ready"
            and h.vault.open_json(a.payload_cipher)["ready"]["deadline"] == deadline
        )
        assert b.status == "patching" and b.revision == second.revision + 1


async def test_hour_deadline_survives_transcript_and_menu(db, proposal):
    from app.db import EventRequest
    from app.event_queue import enqueue
    from tests.test_dialog import message
    from tests.test_event_flow import request

    h = await setup_new(db, proposal)
    await h.flow.accept(message(1, "первая"))
    await settle(h)
    req = await request(h)
    data = h.vault.open_json(req.payload_cipher)
    deadline = data["ready"]["deadline"]
    async with h.sessions.begin() as s:
        row = await s.get(EventRequest, req.id)
        data["voices"] = [
            {"transcript": "встреча", "source_message_id": 1001, "received_at": data["received_at"]}
        ]
        row.payload_cipher = h.vault.seal_json(data)
        row.card_version += 1
        await enqueue(s, row, "card")
    await settle(h)
    await click_new(h, await request(h), "transcript.0", 2)
    await click_new(h, await request(h), "transcript_back", 3)
    assert h.vault.open_json((await request(h)).payload_cipher)["ready"]["deadline"] == deadline
    assert h.events.insert_calls == 0


async def test_overdue_timer_after_start_asks_instead_of_creating(db, proposal):
    from sqlalchemy import update

    from app.db import EventJob, now
    from tests.test_dialog import message
    from tests.test_event_flow import request

    h = await setup_new(db, proposal)
    await h.flow.accept(message(1, "встреча"))
    await settle(h)
    req = await request(h)
    data = h.vault.open_json(req.payload_cipher)
    late = datetime.fromisoformat(data["resolved"]["start"]) + timedelta(minutes=1)
    h.pipeline.clock = lambda: late
    h.pipeline.pending.clock = lambda: late
    async with h.sessions.begin() as s:
        await s.execute(update(EventJob).where(EventJob.kind == "timer").values(run_at=now()))
    await settle(h)
    row = await request(h)
    assert row.status == "awaiting" and row.awaiting_field == "date"
    assert h.vault.open_json(row.payload_cipher)["parsed"]["summary"] == proposal["summary"]
    assert h.events.insert_calls == 0


async def test_start_passed_during_availability_read_never_inserts(db, proposal):
    from tests.test_dialog import message
    from tests.test_event_flow import request

    h = await setup_new(db, proposal)

    async def slow_conflicts(calendars, start, *args, **kwargs):
        h.pipeline.clock = lambda: datetime.fromisoformat(start) + timedelta(seconds=1)
        return []

    h.events.conflicts = slow_conflicts
    await h.flow.accept(message(1, "встреча"))
    await settle(h)
    assert (await request(h)).status == "awaiting" and h.events.insert_calls == 0
