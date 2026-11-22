import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.calendar_sync import JOB_ID, CalendarSync, projection, render_changes, wake_sync
from app.db import Calendar, EventJob, GoogleConnection, now
from app.event_queue import Worker


def event(identifier="a", hour=10, **extra):
    return dict(
        id=identifier,
        iCalUID=identifier,
        summary="встреча <тест>",
        start={"dateTime": f"2026-11-28T{hour:02}:00:00+03:00"},
        end={"dateTime": f"2026-11-28T{hour + 1:02}:00:00+03:00"},
        **extra,
    )


def response(items=(), token="t1", page=None, status=200):
    return httpx.Response(
        status, json=dict(items=list(items), nextSyncToken=token, nextPageToken=page)
    )


def unit_handler():
    pipe = SimpleNamespace(events=SimpleNamespace(request=AsyncMock()))
    return (
        pipe,
        CalendarSync(pipe),
        SimpleNamespace(id=1, google_id="cal", account_id="acc", title="календарь"),
    )


@pytest.mark.asyncio
async def test_baseline_pages_and_technical_updates():
    p, h, c = unit_handler()
    p.events.request.side_effect = [
        response([event()], page="p2"),
        response([event("b")]),
        response([event(etag="new", updated="later")], "t2"),
    ]
    state = {}
    assert await h.page(c, state, set()) == []
    assert "events" not in state
    assert await h.page(c, state, set()) == []
    assert len(state["events"]) == 2
    assert p.events.request.call_args.kwargs["params"]["pageToken"] == "p2"
    assert await h.page(c, state, set()) == []
    assert p.events.request.call_args.kwargs["params"]["syncToken"] == "t1"
    assert "timeMin" not in p.events.request.call_args.kwargs["params"]


@pytest.mark.asyncio
async def test_creation_move_cancel_own_and_external_change():
    p, h, c = unit_handler()
    p.events.request.side_effect = [
        response([event()]),
        response([event(hour=12), event("own"), event("new")], "t2"),
        response([event(status="cancelled"), event("own", hour=14)], "t3"),
    ]
    state = {}
    await h.page(c, state, set())
    changes = await h.page(
        c, state, {"own": dict(value=projection(event("own")), operation="create-own")}
    )
    assert len(changes) == 2
    assert changes[0]["before"]["start"] != changes[0]["after"]["start"]
    changes = await h.page(
        c, state, {"own": dict(value=projection(event("own")), operation="create-own")}
    )
    assert len(changes) == 2
    assert changes[0]["after"] is None
    assert changes[1]["before"] and changes[1]["after"]


@pytest.mark.asyncio
async def test_expired_token_and_restart_baseline():
    p, h, c = unit_handler()
    p.events.request.side_effect = [
        response([event()]),
        response(status=410),
        response([event("b")], page="p"),
        response([event("c")], "new"),
    ]
    state = {}
    await h.page(c, state, set())
    assert await h.page(c, state, set()) == []
    assert state == {}
    assert await h.page(c, state, set()) == []
    state = copy.deepcopy(state)
    assert await CalendarSync(p).page(c, state, set()) == []
    assert set(state["events"]) == {"b", "c"}


@pytest.mark.asyncio
async def test_failed_page_and_page_cycle():
    p, h, c = unit_handler()
    p.events.request.side_effect = [
        response([event()], page="p"),
        response(page="q"),
        response(page="p"),
    ]
    state = {}
    await h.page(c, state, set())
    await h.page(c, state, set())
    with pytest.raises(ValueError, match="repeated_page"):
        await h.page(c, state, set())
    assert "events" not in state


def test_html_times_all_day_and_aggregate_limit():
    before, after = projection(event()), projection(event(hour=12))
    text = render_changes(
        {"a": dict(before=before, after=after, calendar="<cal>")}, "Europe/Moscow"
    )
    assert "было:" in text and "стало:" in text and "&lt;cal&gt;" in text
    assert "+0300" not in text and "&lt;тест&gt;" in text
    all_day = projection(dict(id="day", start={"date": "2026-11-28"}, end={"date": "2026-11-29"}))
    changes = {str(i): dict(before=None, after=all_day, calendar="calendar") for i in range(100)}
    text = render_changes(changes, "Europe/Moscow")
    assert "весь день" in text and "ещё изменений:" in text and len(text) < 4000


async def setup(db):
    sessions, _, vault, settings = db
    settings.calendar_sync_enabled = settings.change_notifications_enabled = True
    p = SimpleNamespace(
        settings=settings,
        sessions=sessions,
        vault=vault,
        bot=SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=123)),
            delete_message=AsyncMock(),
        ),
        events=SimpleNamespace(request=AsyncMock()),
    )
    clock = [datetime(2026, 11, 22, tzinfo=UTC)]
    async with sessions.begin() as s:
        s.add(GoogleConnection(owner_id=1234, account_calendar_id="acc", status="connected"))
        s.add(
            Calendar(
                owner_id=1234,
                account_id="acc",
                google_id="cal",
                title="calendar",
                access_role="owner",
                notify_changes=True,
            )
        )
        await wake_sync(s, settings)
    job = await Worker(sessions, p).claim()
    return p, CalendarSync(p, clock=lambda: clock[0]), job, clock


async def saved(p):
    async with p.sessions() as s:
        row = await s.get(EventJob, JOB_ID)
        return p.vault.open_json(row.payload_cipher)


@pytest.mark.asyncio
async def test_durable_notification_delivery_and_cleanup(db):
    p, h, j, clock = await setup(db)
    p.events.request.side_effect = [response([event()]), response([event(hour=12)], "t2")]
    await h(j)
    p.bot.send_message.assert_not_awaited()
    clock[0] += timedelta(minutes=5)
    await h(j)
    assert len((await saved(p))["pending"]) == 1
    p.bot.send_message.assert_not_awaited()
    clock[0] += timedelta(seconds=30)
    await CalendarSync(p, clock=lambda: clock[0])(j)
    assert p.bot.send_message.await_count == 1
    assert "стало:" in p.bot.send_message.call_args.kwargs["text"]
    clock[0] += timedelta(seconds=120)
    await h(j)
    p.bot.delete_message.assert_not_awaited()
    from sqlalchemy import select

    from app.db import UnreadItem

    async with p.sessions.begin() as session:
        item = await session.scalar(select(UnreadItem))
        assert item.delivery == "sent" and item.read_at is None
        item.read_at = now()
    await h(j)
    p.bot.delete_message.assert_awaited_once_with(chat_id=1234, message_id=123, request_timeout=10)
    assert p.bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_uncertain_send_not_duplicated_and_stale_lease(db):
    p, h, j, clock = await setup(db)
    p.events.request.side_effect = [response([event()]), response([event(hour=12)], "t2")]
    await h(j)
    clock[0] += timedelta(minutes=5)
    await h(j)
    p.bot.send_message.side_effect = TimeoutError()
    clock[0] += timedelta(seconds=30)
    with pytest.raises(TimeoutError):
        await h(j)
    await h(j)
    from sqlalchemy import select

    from app.db import UnreadItem

    async with p.sessions() as session:
        item = await session.scalar(select(UnreadItem))
        assert item.delivery == "uncertain" and item.read_at is None
    assert p.bot.send_message.await_count == 1
    async with p.sessions.begin() as s:
        row = await s.get(EventJob, JOB_ID)
        row.lease_until = now() - timedelta(seconds=1)
    assert not await h.save(j, {})


@pytest.mark.asyncio
async def test_disable_discards_pending_and_reenable_is_silent(db):
    p, h, j, clock = await setup(db)
    p.events.request.side_effect = [
        response([event()]),
        response([event(hour=12)], "t2"),
        response([event(hour=14)], "fresh"),
    ]
    await h(j)
    clock[0] += timedelta(minutes=5)
    await h(j)
    async with p.sessions.begin() as s:
        cal = await s.get(Calendar, 1)
        cal.notify_changes = False
    clock[0] += timedelta(seconds=30)
    await h(j)
    assert (await saved(p))["pending"] == {}
    p.bot.send_message.assert_not_awaited()
    async with p.sessions.begin() as s:
        cal = await s.get(Calendar, 1)
        cal.notify_changes = True
    clock[0] += timedelta(minutes=5)
    await h(j)
    p.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_recurring_exception_cancel_and_repeat_no_duplicate():
    p, h, c = unit_handler()
    parent = event("series", recurrence=["RRULE:FREQ=WEEKLY"])
    cancelled = dict(
        id="instance",
        recurringEventId="series",
        originalStartTime={"dateTime": "2026-12-05T10:00:00+03:00"},
        status="cancelled",
    )
    p.events.request.side_effect = [
        response([parent]),
        response([cancelled], "t2"),
        response([cancelled], "t3"),
    ]
    state = {}
    await h.page(c, state, {"series"})
    changes = await h.page(c, state, {"series"})
    assert len(changes) == 1 and changes[0]["after"] is None
    assert changes[0]["before"]["start"] == cancelled["originalStartTime"]
    assert changes[0]["before"]["end"]["dateTime"] == "2026-12-05T11:00:00+03:00"
    assert await h.page(c, state, {"series"}) == []


def test_long_description_change_is_not_silently_truncated():
    assert projection(event(description="x" * 5000 + "a")) != projection(
        event(description="x" * 5000 + "b")
    )


@pytest.mark.asyncio
async def test_cleanup_continues_past_already_deleted_notifications(db):
    p, h, j, clock = await setup(db)
    p.events.request.return_value = response()
    await h(j)
    data = await saved(p)
    expiry = (clock[0] - timedelta(minutes=1)).isoformat()
    data["delivered"] = [dict(id=i, status="deleted", expires=expiry) for i in range(5)]
    data["delivered"].append(dict(id=999, status="sent", expires=expiry))
    assert await h.save(j, data)
    await h(j)
    p.bot.delete_message.assert_not_awaited()  # Legacy unread IDs no longer expire.
