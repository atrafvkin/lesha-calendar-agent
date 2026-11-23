from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText

from app.db import Calendar, EventJob, GoogleConnection, Owner, ScheduleState, now
from app.event_queue import Worker
from app.schedule import JOB_ID, Schedule, next_schedule_tick, wake_schedule


async def setup(db, stamp="2026-11-22T06:59:00+03:00", *, connected=True):
    sessions, google, vault, settings = db
    settings.schedule_enabled = settings.calendar_sync_enabled = True
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=100)),
        edit_message_text=AsyncMock(),
        delete_message=AsyncMock(),
    )
    pipe = SimpleNamespace(
        settings=settings,
        sessions=sessions,
        vault=vault,
        bot=bot,
        parser=SimpleNamespace(
            _request=AsyncMock(
                return_value=({"selected_ids": []}, {"model": "test", "usage": {"input_tokens": 5}})
            )
        ),
        events=SimpleNamespace(fresh_calendars=AsyncMock(), request=AsyncMock()),
    )
    clock = [datetime.fromisoformat(stamp)]
    handler = Schedule(pipe, clock=lambda: clock[0])
    async with sessions.begin() as s:
        if connected:
            s.add(
                GoogleConnection(owner_id=settings.owner_telegram_id, account_calendar_id="account")
            )
        await wake_schedule(s, settings)
    worker = Worker(sessions, handler)
    job = await worker.claim()
    return pipe, handler, job, clock


async def state(pipe):
    async with pipe.sessions() as s:
        row = await s.get(ScheduleState, pipe.settings.owner_telegram_id)
        return pipe.vault.open_json(row.payload_cipher)


async def add_calendar(pipe, section="mine", identifier="one"):
    async with pipe.sessions.begin() as s:
        s.add(
            Calendar(
                owner_id=pipe.settings.owner_telegram_id,
                account_id="account",
                google_id=identifier,
                title="synthetic",
                access_role="owner",
                section=section,
                available=True,
            )
        )


@pytest.mark.asyncio
async def test_initial_update_7am_and_restart(db):
    p, h, j, clock = await setup(db)
    await h(j)
    assert (await state(p))["message_id"] == 100
    assert p.bot.send_message.await_count == 1
    assert p.bot.send_message.call_args.kwargs["text"].count("событий нет") == 3
    await Schedule(p, clock=lambda: clock[0])(j)
    assert p.bot.send_message.await_count == 1
    clock[0] += timedelta(minutes=1)
    p.bot.send_message.return_value = SimpleNamespace(message_id=101)
    await h(j)
    saved = await state(p)
    assert saved["morning_date"] == "2026-11-22"
    assert saved["message_id"] == 101
    p.bot.delete_message.assert_awaited_once_with(chat_id=1234, message_id=100)
    assert p.parser._request.await_count == 1
    await h(j)
    assert p.bot.send_message.await_count == 2
    assert p.parser._request.await_count == 1


@pytest.mark.asyncio
async def test_unknown_send_not_repeated(db):
    p, h, j, _ = await setup(db)
    p.bot.send_message.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await h(j)
    assert (await state(p))["delivery"] == "sending"
    await Schedule(p)(j)
    assert p.bot.send_message.await_count == 1
    assert (await state(p))["delivery"] == "uncertain"


@pytest.mark.asyncio
async def test_pages_edits_deletion_failure_and_recovery(db):
    p, h, j, _ = await setup(db, "2026-11-22T08:00:00+03:00")
    await add_calendar(p)
    event = {
        "id": "one",
        "summary": "meeting",
        "start": {"dateTime": "2026-11-22T10:00:00+03:00"},
        "end": {"dateTime": "2026-11-22T11:00:00+03:00"},
    }
    p.events.request.side_effect = [
        httpx.Response(200, json={"items": [], "nextPageToken": "two"}),
        httpx.Response(200, json={"items": [event]}),
    ]
    await h(j)
    assert p.events.request.call_args.kwargs["params"]["pageToken"] == "two"
    assert "meeting" in p.bot.send_message.call_args.kwargs["text"]
    p.events.request.side_effect = None
    p.events.request.return_value = httpx.Response(200, json={"items": []})
    await h(j)
    assert p.bot.send_message.await_count == 1
    assert "meeting" not in p.bot.edit_message_text.call_args.kwargs["text"]
    p.events.request.return_value = httpx.Response(503)
    await h(j)
    assert "неполное" in p.bot.edit_message_text.call_args.kwargs["text"]
    assert (await state(p))["unavailable"] == ["mine"]
    p.events.request.return_value = httpx.Response(200, json={"items": [event]})
    await h(j)
    assert not (await state(p))["unavailable"]
    assert p.bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_google_and_gpt_outages_do_not_invent_empty(db):
    p, h, j, _ = await setup(db, "2026-11-22T09:00:00+03:00")
    p.events.fresh_calendars.side_effect = RuntimeError()
    await h(j)
    assert "событий нет" not in p.bot.send_message.call_args.kwargs["text"]
    assert p.parser._request.await_count == 0
    p.events.fresh_calendars.side_effect = None
    p.parser._request.side_effect = RuntimeError()
    # New local date starts one attempt; an outage is not retried every poll.
    h.clock = lambda: datetime.fromisoformat("2026-11-23T08:00:00+03:00")
    p.bot.send_message.return_value = SimpleNamespace(message_id=101)
    await h(j)
    await h(j)
    assert p.parser._request.await_count == 1
    assert (await state(p))["analyses"]["2026-11-23"]["status"] == "unavailable"


@pytest.mark.asyncio
async def test_timezone_and_midnight_edit_same_message(db):
    p, h, j, clock = await setup(db, "2026-11-22T23:59:00+03:00")
    await h(j)
    clock[0] += timedelta(minutes=1)
    await h(j)
    assert p.bot.send_message.await_count == 1
    assert "23 ноября" in p.bot.edit_message_text.call_args.kwargs["text"]
    async with p.sessions.begin() as s:
        owner = await s.get(Owner, 1234)
        owner.timezone = "America/New_York"
    await h(j)
    assert "22 ноября" in p.bot.edit_message_text.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_stale_lease_and_concurrent_wakeup(db):
    p, h, j, _ = await setup(db)
    async with p.sessions.begin() as s:
        await wake_schedule(s, p.settings)
    await h(j)
    p.bot.send_message.assert_not_awaited()
    async with p.sessions.begin() as s:
        row = await s.get(EventJob, JOB_ID)
        row.revision = j.revision
        row.lease_until = now() - timedelta(seconds=1)
    await h(j)
    p.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_deleted_message_recovery(db):
    p, h, j, _ = await setup(db)
    await h(j)
    await add_calendar(p)
    p.events.request.return_value = httpx.Response(503)
    p.bot.edit_message_text.side_effect = TelegramBadRequest(
        method=EditMessageText(text="x"), message="message to edit not found"
    )
    p.bot.send_message.return_value = SimpleNamespace(message_id=101)
    await h(j)
    assert (await state(p))["message_id"] == 101


def test_schedule_exact_boundary_and_dst():
    stamp = datetime.fromisoformat("2026-11-22T06:59:59+03:00")
    assert next_schedule_tick(stamp, "Europe/Moscow") == datetime.fromisoformat(
        "2026-11-22T04:00:00+00:00"
    )
    stamp = datetime.fromisoformat("2026-03-29T00:59:59+00:00")
    assert next_schedule_tick(stamp, "Europe/Berlin") > stamp.astimezone(UTC)


@pytest.mark.asyncio
async def test_uid_dedup_keeps_distinct_events_and_view_excluded(db):
    p, h, j, _ = await setup(db)
    for section in ("view", "olya", "mine", "household"):
        await add_calendar(p, section, section)
    event = {
        "id": "one",
        "iCalUID": "shared",
        "summary": "same",
        "start": {"dateTime": "2026-11-22T10:00:00+03:00"},
        "end": {"dateTime": "2026-11-22T11:00:00+03:00"},
    }
    p.events.request.return_value = httpx.Response(
        200, json={"items": [event, {**event, "id": "two", "iCalUID": "different"}]}
    )
    rows, failed = await h.read("Europe/Moscow", datetime(2026, 11, 22).date())
    assert not failed and len(rows) == 2
    assert all(r["section"] == "mine" for r in rows)
    assert p.events.request.await_count == 3


@pytest.mark.asyncio
async def test_worker_claim_single_and_catchup_seed(db):
    p, h, j, clock = await setup(db, "2026-11-22T10:00:00+03:00")
    second = Worker(p.sessions, h)
    assert await second.claim() is None
    await h(j)
    assert (await state(p))["morning_date"] == "2026-11-22"
    assert p.parser._request.await_count == 1
    # Restart reseeds the same unique job, not a second daily delivery.
    async with p.sessions.begin() as s:
        await wake_schedule(s, p.settings)
        row = await s.get(EventJob, JOB_ID)
        row.status = "pending"
    new = await second.claim()
    await Schedule(p, clock=lambda: clock[0])(new)
    assert p.bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_expired_previous_schedule_is_recorded(db):
    p, h, j, clock = await setup(db, "2026-11-22T08:00:00+03:00")
    await h(j)
    clock[0] += timedelta(days=3)
    p.bot.send_message.return_value = SimpleNamespace(message_id=101)
    await h(j)
    assert (await state(p))["retired"][0]["status"] == "expired"
    p.bot.delete_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_old_worker_consumption_during_rolling_deploy_is_repaired(db):
    p, h, j, _ = await setup(db)
    # Simulate the previous runtime consuming an unknown kind before it is drained.
    async with p.sessions.begin() as s:
        row = await s.get(EventJob, JOB_ID)
        row.status = "done"
        row.lease_token = None
        row.lease_until = None
    h.settings = p.settings
    worker = Worker(p.sessions, h)
    new = await worker.claim()
    assert new and new.kind == "schedule" and new.revision > j.revision
    assert await worker.claim() is None
    await h(new)
    assert (await state(p))["delivery"] == "delivered"
