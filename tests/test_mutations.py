from copy import deepcopy
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app.db import Calendar, CalendarMutation, EventRequest, UnreadItem
from app.event_patch import apply_patch
from app.google import GoogleProblem
from tests.test_dialog import message
from tests.test_event_flow import request
from tests.test_flow_c import click_new, settle, setup_new


def test_patch_keeps_unrequested_fields_and_duration(proposal):
    proposal.update(
        date="2035-11-21",
        start_time="13:00",
        end_time="14:30",
        location="адрес",
        description="сохранить",
    )
    candidate = dict(
        proposal, start_time="15:30", summary="модель выдумала", calendar_id=99, location="другое"
    )
    got = apply_patch(
        proposal, dict(fields=["time"], proposal=candidate), dict(timezone_snapshot="Europe/Moscow")
    )
    assert got["summary"] == proposal["summary"] and got["calendar_id"] == proposal["calendar_id"]
    assert got["location"] == "адрес" and got["description"] == "сохранить"
    assert (
        got["start_time"] == "15:30" and got["duration_minutes"] == 90 and got["end_time"] is None
    )


async def setup_created(db, proposal):
    h = await setup_new(db, proposal)
    await h.flow.accept(message(1, "встреча 21 ноября 2035 в 15:30"))
    await settle(h)
    await click_new(h, await request(h), "add_now", 2)
    req = await request(h)
    assert req.status == "succeeded"
    async with h.sessions() as session:
        source = await session.get(
            Calendar, h.vault.open_json(req.payload_cipher)["resolved"]["calendar_id"]
        )
    h.events.http_calls = []
    h.events.fail_after = None
    for value in h.events.saved.values():
        value["etag"] = "version1"

    async def api(method, calendar, account, event_id=None, **kwargs):
        h.events.http_calls.append((method, calendar, event_id, deepcopy(kwargs)))
        key = (calendar, event_id)
        # Store moved events under a tuple to distinguish source/destination.
        current = h.events.saved.get(
            key, h.events.saved.get(event_id) if calendar == source.google_id else None
        )
        if method == "GET":
            return httpx.Response(200, json=deepcopy(current)) if current else httpx.Response(404)
        assert current
        if kwargs.get("headers", {}).get("If-Match") != current["etag"]:
            return httpx.Response(412)
        if method == "PATCH":
            current.update(deepcopy(kwargs["json"]))
            current["etag"] += "x"
        elif method == "DELETE":
            h.events.saved[key] = None
            h.events.saved.pop(event_id, None)
        elif method == "POST" and kwargs.get("move"):
            destination = kwargs["params"]["destination"]
            h.events.saved[(destination, event_id)] = current
            h.events.saved[key] = None
            h.events.saved.pop(event_id, None)
            current["etag"] += "m"
        else:
            raise AssertionError(method)
        if h.events.fail_after == method:
            h.events.fail_after = None
            raise GoogleProblem("write_uncertain")
        return (
            httpx.Response(204)
            if method == "DELETE"
            else httpx.Response(200, json=deepcopy(current))
        )

    h.events.request = api
    return h, req


async def edit(h, req, fields, uid=3, **values):
    await click_new(h, req, "edit_created", uid)
    req = await request(h)
    assert req.status == "awaiting" and req.awaiting_field == "created_edit"
    data = h.vault.open_json(req.payload_cipher)
    h.parser._request = AsyncMock(
        return_value=(
            dict(fields=fields, proposal=dict(data["parsed"], **values)),
            {"model": "mock"},
        )
    )
    await h.flow.accept(message(uid + 1, "перенеси на 16:30"))
    await settle(h)
    req = await request(h)
    assert req.status == "edit_proposal", (req.status, h.vault.open_json(req.payload_cipher))
    return req


@pytest.mark.parametrize("lost", [False, True])
async def test_edit_preview_same_id_and_unknown_reply_reconciliation(db, proposal, lost):
    h, req = await setup_created(db, proposal)
    identifier = h.vault.open_json(req.payload_cipher)["result"]["id"]
    req = await edit(h, req, ["time"], start_time="16:30")
    assert h.events.saved[identifier]["start"]["dateTime"].endswith("15:30:00+03:00")
    if lost:
        h.events.fail_after = "PATCH"
    await click_new(h, req, "save_edit", 5)
    req = await request(h)
    assert req.status == "succeeded"
    assert h.events.insert_calls == 1
    assert h.events.saved[identifier]["start"]["dateTime"].endswith("16:30:00+03:00")
    assert sum(c[0] == "PATCH" for c in h.events.http_calls) == 1
    async with h.sessions() as s:
        operations = list(await s.scalars(select(CalendarMutation)))
        assert len(operations) == 1 and operations[0].status == "done"
    # Duplicate update / stale button never writes again.
    await click_new(h, req, "save_edit", 5)
    assert sum(c[0] == "PATCH" for c in h.events.http_calls) == 1


async def test_external_change_prevents_overwrite(db, proposal):
    h, req = await setup_created(db, proposal)
    identifier = h.vault.open_json(req.payload_cipher)["result"]["id"]
    req = await edit(h, req, ["time"], start_time="16:30")
    h.events.saved[identifier].update(etag="external", summary="другое название")
    await click_new(h, req, "save_edit", 5)
    assert (await request(h)).status == "edit_conflict"
    assert not any(c[0] == "PATCH" for c in h.events.http_calls)
    assert h.events.saved[identifier]["summary"] == "другое название"


async def test_cancel_edit_and_leave_never_change_google(db, proposal):
    h, req = await setup_created(db, proposal)
    req = await edit(h, req, ["time"], start_time="16:30")
    await click_new(h, req, "cancel_edit", 5)
    req = await request(h)
    assert req.status == "succeeded"
    await click_new(h, req, "leave", 6)
    assert not any(c[0] != "GET" for c in h.events.http_calls)
    async with h.sessions() as s:
        assert not list(await s.scalars(select(UnreadItem).where(UnreadItem.read_at.is_(None))))


async def test_delete_unknown_is_reconciled_and_duplicate_safe(db, proposal):
    h, req = await setup_created(db, proposal)
    h.events.fail_after = "DELETE"
    await click_new(h, req, "delete_created", 3)
    assert (await request(h)).status == "deleted"
    assert sum(c[0] == "DELETE" for c in h.events.http_calls) == 1
    await click_new(h, req, "delete_created", 4)
    assert sum(c[0] == "DELETE" for c in h.events.http_calls) == 1


async def test_move_unknown_preserves_single_event_and_patches_destination(db, proposal):
    h, req = await setup_created(db, proposal)
    async with h.sessions() as s:
        destination = await s.scalar(select(Calendar).order_by(Calendar.id.desc()))
    req = await edit(h, req, ["calendar", "time"], calendar_id=destination.id, start_time="16:30")
    h.events.fail_after = "POST"
    await click_new(h, req, "save_edit", 5)
    req = await request(h)
    assert req.status == "succeeded"
    data = h.vault.open_json(req.payload_cipher)
    assert data["created_target"]["google_id"] == destination.google_id
    assert len([v for v in h.events.saved.values() if v]) == 1
    assert sum(c[0] == "POST" for c in h.events.http_calls) == 1
    assert h.events.insert_calls == 1


async def test_unknown_mutation_blocks_another_owner_write(db, proposal):
    from app.pending import other_unknown_write

    h, req = await setup_created(db, proposal)
    async with h.sessions.begin() as s:
        other = EventRequest(
            id="f" * 32,
            owner_id=req.owner_id,
            update_id=999,
            revision=1,
            status="checking",
            payload_cipher=req.payload_cipher,
        )
        s.add(other)
        s.add(
            CalendarMutation(
                id="e" * 32,
                request_id=req.id,
                revision=100,
                kind="edit",
                status="sending",
                payload_cipher=h.vault.seal_json({}),
            )
        )
        await s.flush()
        assert await other_unknown_write(s, other)


@pytest.mark.parametrize("action", ["edit_created", "delete_created"])
async def test_series_requires_explicit_scope_before_mutation(db, proposal, action):
    h, req = await setup_created(db, proposal)
    identifier = h.vault.open_json(req.payload_cipher)["result"]["id"]
    h.events.saved[identifier]["recurrence"] = ["RRULE:FREQ=WEEKLY;BYDAY=WE;COUNT=3"]
    await click_new(h, req, action, 3)
    req = await request(h)
    assert req.status == ("edit_scope" if action == "edit_created" else "delete_scope")
    assert not any(c[0] != "GET" for c in h.events.http_calls)
    await click_new(h, req, "scope.all", 4)
    req = await request(h)
    assert req.status == ("awaiting" if action == "edit_created" else "deleted")


async def test_serialized_writes_wait_for_owner_lock(db, proposal):
    from sqlalchemy import update

    from app.db import EventJob, now
    from app.pending import write_lock

    h = await setup_new(db, proposal)
    await h.flow.accept(message(1, "заявка"))
    await settle(h)
    req = await request(h)
    # Hold the same database lock as a competing writer, without waiting an hour.
    async with h.sessions.begin() as session:
        assert await write_lock(session, req.owner_id)
        from app.event_cards import callback

        await h.flow.accept(
            message(2, "", callback=callback(req, "add_now"), message_id=req.card_message_id)
        )
        for _ in range(3):
            await h.worker.tick()
        assert h.events.insert_calls == 0
    async with h.sessions.begin() as session:
        await session.execute(
            update(EventJob)
            .where(EventJob.kind == "work", EventJob.status == "pending")
            .values(run_at=now())
        )
    await settle(h)
    assert h.events.insert_calls == 1


async def test_plain_edit_time_does_not_call_model(proposal):
    from types import SimpleNamespace

    from app.event_patch import propose

    parser = SimpleNamespace(_request=AsyncMock())
    proposal.update(date="2035-11-21", start_time="13:00", end_time="14:30")
    parsed, fields, usage = await propose(
        parser,
        proposal,
        "15:30",
        dict(
            timezone_snapshot="Europe/Moscow",
            received_at="2026-11-22T09:00:00+03:00",
            reference_at="2026-11-22T09:00:00+03:00",
        ),
        [],
    )
    assert parsed["start_time"] == "15:30" and parsed["duration_minutes"] == 90
    assert fields == ["time"] and usage["total_tokens"] == 0
    parser._request.assert_not_awaited()
