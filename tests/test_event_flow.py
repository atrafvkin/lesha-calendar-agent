import asyncio
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import select, update

from app.db import Calendar, DraftRevision, EventJob, EventRequest, Owner, WriteOperation, now
from app.event_cards import callback
from app.event_flow import EventFlow
from app.event_pipeline import EventPipeline
from app.event_queue import Worker
from app.google import GoogleProblem
from tests.test_persistence import calendars, token
from tests.test_security import incoming


class FakeEvents:
    def __init__(self, sessions):
        self.sessions = sessions
        self.saved = {}
        self.insert_calls = 0
        self.lost_reply = False
        self.overlaps = []
        self.fail_check = False

    async def fresh_calendars(self, account=None):
        async with self.sessions() as s:
            rows = (await s.scalars(select(Calendar).order_by(Calendar.id))).all()
            return "one@test", [
                {
                    "id": c.id,
                    "google_id": c.google_id,
                    "account_id": c.account_id,
                    "title": c.title,
                    "purpose": c.purpose,
                    "description": c.google_description,
                    "busy": c.busy,
                    "available": c.available,
                    "role": c.access_role,
                    "timezone": "Europe/Moscow",
                }
                for c in rows
            ]

    def writable(self, rows):
        return [c for c in rows if c["available"] and c["role"] in ("owner", "writer")]

    async def conflicts(self, *args, **kwargs):
        if self.fail_check:
            raise GoogleProblem("check_failed")
        return deepcopy(self.overlaps)

    async def insert(self, operation):
        self.insert_calls += 1
        body = deepcopy(operation["body"])
        body.update(
            htmlLink="https://calendar.google.com/calendar/event?eid=test", status="confirmed"
        )
        self.saved[body["id"]] = body
        if self.lost_reply:
            self.lost_reply = False
            raise GoogleProblem("write_uncertain")
        return body

    async def get(self, operation):
        return self.saved.get(operation["body"]["id"])


def transport():
    return SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)),
        edit_message_text=AsyncMock(),
        delete_message=AsyncMock(return_value=True),
        answer_callback_query=AsyncMock(),
    )


async def setup(db, draft):
    sessions, google, vault, settings = db
    settings.event_write_mode = "owner"
    async with sessions.begin() as s:
        await google.save_tokens(
            s, token(), [calendars()[0], dict(calendars()[1], accessRole="writer")]
        )
        first = await s.scalar(select(Calendar).order_by(Calendar.id))
        first.busy = True
        draft["calendar_id"] = first.id
    draft["date"] = "2035-11-21"
    parser = SimpleNamespace(
        parse=AsyncMock(return_value=(draft, {"model": "mock", "usage": {"total_tokens": 1}}))
    )
    events = FakeEvents(sessions)
    bot = transport()
    flow = EventFlow(settings, sessions, vault)
    pipeline = EventPipeline(settings, sessions, vault, bot, parser, events)
    return SimpleNamespace(
        sessions=sessions,
        vault=vault,
        settings=settings,
        bot=bot,
        parser=parser,
        events=events,
        flow=flow,
        pipeline=pipeline,
        worker=Worker(sessions, pipeline),
    )


async def drain(h, limit=40):
    for _ in range(limit):
        async with h.sessions.begin() as s:
            await s.execute(
                update(EventJob).where(EventJob.status == "pending").values(run_at=now())
            )
        if not await h.worker.tick():
            return
    raise AssertionError("queue did not settle")


async def request(h):
    async with h.sessions() as s:
        return await s.scalar(select(EventRequest).order_by(EventRequest.created_at.desc()))


async def click(h, req, action, uid=2):
    await h.flow.accept(incoming(uid=uid, callback=callback(req, action)))
    await drain(h)


async def test_fast_inbox_duplicate_complete_and_restart(db, proposal):
    h = await setup(db, proposal)
    msg = incoming(text="21 ноября 2035 в 15:30 встреча, primary")
    await asyncio.gather(*(h.flow.accept(msg) for _ in range(8)))
    h.parser.parse.assert_not_awaited()
    assert h.events.insert_calls == 0
    await drain(h)
    req = await request(h)
    assert req.status == "succeeded"
    assert h.events.insert_calls == 1 and h.parser.parse.await_count == 1
    h.worker = Worker(h.sessions, h.pipeline)
    await h.flow.accept(msg)
    await drain(h)
    assert h.events.insert_calls == 1
    assert h.bot.send_message.await_count == 1
    last_card = h.bot.edit_message_text.call_args or h.bot.send_message.call_args
    assert "<b>дата:</b>" in last_card.kwargs["text"]
    assert last_card.kwargs["link_preview_options"].is_disabled
    async with h.sessions() as s:
        op = await s.get(WriteOperation, req.id)
        body = h.vault.open_json(op.payload_cipher)["body"]
        assert "attendees" not in body and "recurrence" not in body
        assert body["reminders"] == {"useDefault": False}
        assert body["end"]["dateTime"].endswith("16:30:00+03:00")


async def test_missing_time_restart_simple_reply_timezone_snapshot_and_stale(db, proposal):
    proposal.update(start_time=None, exact_start=False)
    h = await setup(db, proposal)
    await h.flow.accept(incoming(text="21 ноября 2035 встреча, primary"))
    await drain(h)
    old = await request(h)
    assert old.status == "awaiting" and old.awaiting_field == "time"
    last_card = h.bot.edit_message_text.call_args or h.bot.send_message.call_args
    assert "21 ноября 2035 (среда)" in last_card.kwargs["text"]
    assert "1 час (по умолчанию)" in last_card.kwargs["text"]
    assert "(utc+3)" not in last_card.kwargs["text"]
    assert "Europe/Moscow" not in last_card.kwargs["text"]
    async with h.sessions.begin() as s:
        (await s.get(Owner, 1234)).timezone = "Europe/Berlin"
    h.flow = EventFlow(h.settings, h.sessions, h.vault)
    await h.flow.accept(incoming(uid=2, text="15:30"))
    await h.flow.accept(incoming(uid=3, callback=callback(old, "cancel")))
    await drain(h)
    req = await request(h)
    assert req.status == "succeeded"
    assert h.parser.parse.await_count == 1
    p = h.vault.open_json(req.payload_cipher)
    assert p["resolved"]["timezone"] == "Europe/Moscow"
    async with h.sessions() as s:
        revisions = (
            await s.scalars(select(DraftRevision).where(DraftRevision.request_id == req.id))
        ).all()
        assert len(revisions) == 2


async def test_test_mode_keeps_cleanup_marker_when_model_omits_it(db, proposal):
    h = await setup(db, proposal)
    h.settings.event_write_mode = "test"
    await h.flow.accept(incoming(text="[тест] встреча 21 ноября 2035 в 15:30, primary"))
    await drain(h)
    req = await request(h)
    assert req.status == "succeeded"
    async with h.sessions() as s:
        op = await s.get(WriteOperation, req.id)
        body = h.vault.open_json(op.payload_cipher)["body"]
        assert body["summary"] == "[тест] встреча"


async def test_conflict_three_actions_and_new_material_conflict(db, proposal):
    h = await setup(db, proposal)
    c = {
        "key": "a",
        "title": "занято",
        "calendar": "primary",
        "start": "2035-11-21T12:00:00+00:00",
        "end": "2035-11-21T13:00:00+00:00",
    }
    h.events.overlaps = [c]
    await h.flow.accept(incoming(text="21 ноября 2035 в 15:30 встреча, primary"))
    await drain(h)
    req = await request(h)
    assert req.status == "conflict" and not h.events.insert_calls
    h.events.overlaps.append(dict(c, key="b", title="новый конфликт"))
    await click(h, req, "anyway")
    req = await request(h)
    assert req.status == "conflict" and not h.events.insert_calls
    await click(h, req, "time", uid=3)
    req = await request(h)
    assert req.status == "awaiting" and req.awaiting_field == "time"
    await h.flow.accept(incoming(uid=4, text="17:00"))
    await drain(h)
    req = await request(h)
    await click(h, req, "cancel", uid=5)
    assert (await request(h)).status == "cancelled" and not h.events.insert_calls
    await h.flow.accept(incoming(uid=6, text="21 ноября 2035 в 15:30 встреча, primary"))
    await drain(h)
    req = await request(h)
    await asyncio.gather(
        h.flow.accept(incoming(uid=7, callback=callback(req, "anyway"))),
        h.flow.accept(incoming(uid=8, callback=callback(req, "anyway"))),
    )
    await drain(h)
    assert (await request(h)).status == "succeeded" and h.events.insert_calls == 1


async def test_ambiguous_calendar_buttons_and_busy_error_no_write(db, proposal):
    h = await setup(db, proposal)
    proposal["calendar_id"] = None
    await h.flow.accept(incoming(text="21 ноября 2035 в 15:30 встреча"))
    await drain(h)
    req = await request(h)
    assert req.awaiting_field == "calendar"
    p = h.vault.open_json(req.payload_cipher)
    h.events.fail_check = True
    await click(h, req, f"cal.{p['calendars'][0]['id']}")
    assert (await request(h)).status == "error"
    assert h.events.insert_calls == 0 and h.parser.parse.await_count == 1


async def test_cancel_during_model_does_not_hold_owner_lock_or_revive(db, proposal):
    h = await setup(db, proposal)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(context):
        started.set()
        await release.wait()
        return proposal, {"model": "mock"}

    h.parser.parse.side_effect = slow
    await h.flow.accept(incoming(text="21 ноября 2035 в 15:30 встреча"))
    await h.worker.tick()  # First card.
    task = asyncio.create_task(h.worker.tick())
    await asyncio.wait_for(started.wait(), 2)
    # Processing no longer sends a question with buttons; /cancel stays available.
    await asyncio.wait_for(h.flow.accept(incoming(uid=2, text="/cancel")), 1)
    release.set()
    await task
    await drain(h)
    assert (await request(h)).status == "cancelled" and not h.events.insert_calls


async def test_lost_successful_write_reply_reconciles_after_restart(db, proposal):
    h = await setup(db, proposal)
    h.events.lost_reply = True
    await h.flow.accept(incoming(text="21 ноября 2035 в 15:30 встреча"))
    for _ in range(8):
        async with h.sessions.begin() as s:
            await s.execute(
                update(EventJob).where(EventJob.status == "pending").values(run_at=now())
            )
        await h.worker.tick()
        if (await request(h)).status == "uncertain":
            break
    req = await request(h)
    assert req.status == "uncertain"
    await h.flow.accept(incoming(uid=2, text="/new другая встреча"))
    assert (await request(h)).id == req.id
    h.worker = Worker(h.sessions, h.pipeline)
    await drain(h)
    assert (await request(h)).status == "succeeded" and h.events.insert_calls == 1


async def test_expired_lease_recovers_and_outsiders_do_not_create_state(db, proposal):
    h = await setup(db, proposal)
    await h.flow.accept(incoming(owner=999, text="встреча"))
    assert await request(h) is None
    await h.flow.accept(incoming(text="21 ноября 2035 в 15:30 встреча"))
    abandoned = await h.worker.claim()
    async with h.sessions.begin() as s:
        (await s.get(EventJob, abandoned.id)).lease_until = now() - timedelta(seconds=1)
    h.worker = Worker(h.sessions, h.pipeline)
    await drain(h)
    assert (await request(h)).status == "succeeded"
    assert h.events.insert_calls == 1


async def test_purpose_entry_and_unrelated_text_do_not_replace_draft(db, proposal):
    proposal.update(start_time=None, exact_start=False)
    h = await setup(db, proposal)
    await h.flow.accept(incoming(text="21 ноября 2035 встреча"))
    await drain(h)
    req = await request(h)
    await h.flow.accept(incoming(uid=2, text="новая встреча послезавтра"))
    assert (await request(h)).id == req.id
    await drain(h)
    async with h.sessions.begin() as s:
        owner = await s.get(Owner, 1234)
        owner.edit_calendar_id = proposal["calendar_id"]
        owner.edit_expires_at = now() + timedelta(minutes=15)
    assert not await h.flow.accept(incoming(uid=3, text="назначение календаря"))
    assert (await request(h)).status == "awaiting"


async def test_uncertain_absent_write_new_conflict_requires_consent_same_operation(db, proposal):
    h = await setup(db, proposal)
    original_insert = h.events.insert

    async def dropped_before_response(operation):
        raise GoogleProblem("write_uncertain")

    h.events.insert = dropped_before_response
    await h.flow.accept(incoming(text="21 ноября 2035 в 15:30 встреча"))
    for _ in range(8):
        async with h.sessions.begin() as s:
            await s.execute(
                update(EventJob).where(EventJob.status == "pending").values(run_at=now())
            )
        await h.worker.tick()
        if (await request(h)).status == "uncertain":
            break
    req = await request(h)
    async with h.sessions() as s:
        stable_id = (await s.get(WriteOperation, req.id)).event_id
    h.events.overlaps = [
        {
            "key": "new",
            "title": "занято",
            "calendar": "primary",
            "start": "2035-11-21T12:00:00+00:00",
            "end": "2035-11-21T13:00:00+00:00",
        }
    ]
    await drain(h)
    req = await request(h)
    assert req.status == "conflict"
    await h.flow.accept(incoming(uid=2, text="/new другая встреча"))
    assert (await request(h)).id == req.id
    h.events.insert = original_insert
    await click(h, req, "anyway", uid=3)
    assert (await request(h)).status == "succeeded"
    assert list(h.events.saved) == [stable_id]
