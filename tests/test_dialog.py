from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage
from aiogram.types import Update
from sqlalchemy import select, update

from app.db import EventJob, EventRequest, WriteOperation, now
from app.event_cards import card, duration_label
from app.event_dialog import remember
from app.event_flow import EventFlow
from app.event_queue import Worker, enqueue
from app.event_rules import NeedsField, resolve_draft, simple_answer
from app.image_dates import guard_visual
from tests.test_event_flow import drain, request, setup
from tests.test_images import evidence, visual
from tests.test_security import incoming


def message(uid, text, callback=None, message_id=None):
    data = incoming(uid=uid, text=text, callback=callback).model_dump(mode="json")
    target = data["callback_query"]["message"] if callback else data["message"]
    target["message_id"] = message_id if message_id is not None else 1000 + uid
    return Update.model_validate(data)


async def dialog_setup(db, proposal):
    h = await setup(db, proposal)
    counter = 100

    async def send(**kwargs):
        nonlocal counter
        counter += 1
        return SimpleNamespace(message_id=counter)

    h.bot.send_message.side_effect = send
    return h


def payload(proposal):
    return dict(
        parsed=proposal,
        resolved=dict(
            summary='<b>&" встреча',
            start="2026-11-23T13:00:00+03:00",
            end="2026-11-23T14:30:00+03:00",
            timezone="Europe/Moscow",
        ),
        calendar_title="<семья>&",
        result={"htmlLink": "https://calendar.google.com/calendar/event?eid=a&b=c"},
    )


def test_safe_compact_final_and_missing_link(proposal):
    req = SimpleNamespace(id="x" * 32, revision=1, status="succeeded")
    p = payload(proposal)
    text = card(req, p)["text"]
    assert (
        '<b><a href="https://calendar.google.com/calendar/event?eid=a&amp;b=c">'
        "&lt;b&gt;&amp;&quot; встреча</a></b>" in text
    )
    for part in ["23 ноября (понедельник)", "13:00–14:30", "1 час 30 минут", "&lt;семья&gt;&amp;"]:
        assert part in text
    for part in ["заявка:", "часовой пояс", "Europe/Moscow", "начало:", "окончание:"]:
        assert part not in text
    p["result"] = {}
    assert "<a " not in card(req, p)["text"]
    p["resolved"]["end"] = "2026-11-24T00:30:00+03:00"
    assert "24 ноября (вторник), 00:30" in card(req, p)["text"]


@pytest.mark.parametrize(
    "minutes,expected",
    [(30, "30 минут"), (60, "1 час"), (90, "1 час 30 минут"), (120, "2 часа"), (180, "3 часа")],
)
def test_duration(minutes, expected):
    a = datetime(2026, 11, 21, tzinfo=UTC)
    assert duration_label(a, a + timedelta(minutes=minutes)) == expected


@pytest.mark.parametrize("text", ["23 ноября", "23.11", "23 ноября в 13:00", "23.11 в 13:00"])
def test_year_from_original_request_not_answer(proposal, text):
    p = simple_answer(
        proposal,
        "date",
        text,
        "2027-01-01T01:00:00+03:00",
        "Europe/Moscow",
        "2026-11-21T00:00:00+03:00",
    )
    assert p["date"] == "2026-11-23"
    assert (
        simple_answer(
            proposal, "date", "23.11.2028", year_reference_at="2026-01-01T00:00:00+03:00"
        )["date"]
        == "2028-11-23"
    )


def test_year_boundary_relative_and_impossible_day(proposal):
    p = simple_answer(
        proposal,
        "date",
        "завтра в 15:30",
        "2026-12-31T12:00:00+03:00",
        "Europe/Moscow",
        "2026-01-01T00:00:00+03:00",
    )
    assert p["date"] == "2027-01-01"
    p = simple_answer(proposal, "date", "29 февраля", year_reference_at="2026-01-01T00:00:00+03:00")
    assert p["date"] is None
    ctx = {
        "received_at": "2026-11-21T00:00:00+03:00",
        "timezone_snapshot": "Europe/Moscow",
        "default_duration_minutes": 60,
    }
    p = simple_answer(proposal, "date", "1 января", year_reference_at=ctx["received_at"])
    with pytest.raises(NeedsField):
        resolve_draft(p, ctx, [])


def test_yearless_pixels_but_not_relative_without_anchor(proposal):
    v = visual(proposal)
    v.update(date=None, date_precision="yearless", partial_date="23.11")
    v["date_evidence"] = evidence(
        source="pixels", image_index=0, precision="yearless", excerpt="23 ноября"
    )
    parts = [{"caption": "", "reference_at": "2025-01-01T00:00:00+00:00"}]
    p, meta = guard_visual(v, parts, "Europe/Moscow", received_at="2026-11-21T00:00:00+00:00")
    assert p["date"] == "2026-11-23" and not meta["unresolved_dates"]
    v["date_evidence"] = evidence(
        source="pixels", image_index=0, precision="relative", excerpt="завтра", relative_days=1
    )
    p, meta = guard_visual(v, parts, "Europe/Moscow", received_at="2026-11-21T00:00:00+00:00")
    assert p["date"] is None and "date" in meta["unresolved_dates"]


async def test_questions_new_final_then_scoped_cleanup_restart(db, proposal):
    h = await dialog_setup(db, proposal)
    proposal.update(date=None, start_time=None, exact_start=False)
    await h.flow.accept(message(1, "встреча"))
    await drain(h)
    old = await request(h)
    assert h.bot.send_message.await_count == 1 and h.bot.edit_message_text.await_count == 0
    await h.flow.accept(message(2, "23.11.2035"))
    await drain(h)
    second = await request(h)
    assert second.card_message_id != old.card_message_id
    assert h.bot.send_message.await_count == 2 and not h.bot.edit_message_text.await_count
    h.flow = EventFlow(h.settings, h.sessions, h.vault)
    h.worker = Worker(h.sessions, h.pipeline)
    answer = message(3, "13:00")
    await h.flow.accept(answer)
    await h.flow.accept(answer)
    # Stop after final delivery but before cleanup, simulating restart.
    for _ in range(20):
        await h.worker.tick()
        req = await request(h)
        p = h.vault.open_json(req.payload_cipher)
        if p.get("dialog", {}).get("final_message_id"):
            break
    assert req.status == "succeeded" and not h.bot.delete_message.await_count
    final_id = p["dialog"]["final_message_id"]
    assert final_id not in (old.card_message_id, second.card_message_id)
    h.worker = Worker(h.sessions, h.pipeline)
    await drain(h)
    removed = {c.kwargs["message_id"] for c in h.bot.delete_message.call_args_list}
    assert removed == {1001, 1002, 1003, old.card_message_id, second.card_message_id}
    assert final_id not in removed
    async with h.sessions.begin() as s:
        row = await s.get(EventRequest, req.id)
        await enqueue(s, row, "cleanup")
        await enqueue(s, row, "card")
    await drain(h)
    assert h.bot.send_message.await_count == 3 and h.bot.delete_message.await_count == 5
    assert h.events.insert_calls == 1


async def test_unchanged_question_and_still_live_button(db, proposal):
    proposal.update(start_time=None, exact_start=False)
    h = await dialog_setup(db, proposal)
    await h.flow.accept(message(1, "встреча"))
    await drain(h)
    old = await request(h)
    h.parser.parse.return_value = (dict(proposal, intent="unsupported"), {})
    await h.flow.accept(message(2, "не понял"))
    await drain(h)
    assert h.bot.send_message.await_count == 1
    await h.flow.accept(message(3, "", f"e:{old.id}:{old.revision}:cancel", old.card_message_id))
    await drain(h)
    req = await request(h)
    assert req.status == "cancelled"
    assert h.bot.send_message.call_args.kwargs["text"] == "заявка отменена"


async def test_cleanup_errors_old_messages_other_requests_and_legacy(db, proposal):
    h = await dialog_setup(db, proposal)
    await h.flow.accept(message(1, "2035-11-21 в 15:30 встреча"))
    await drain(h)
    req = await request(h)
    async with h.sessions.begin() as s:
        row = await s.get(EventRequest, req.id)
        p = h.vault.open_json(row.payload_cipher)
        remember(p, 2001, "input", (now() - timedelta(hours=49)).isoformat())
        remember(p, 2002, "question", now().isoformat())
        row.payload_cipher = h.vault.seal_json(p)
        await enqueue(s, row, "cleanup")
    h.bot.delete_message.side_effect = TelegramBadRequest(
        method=DeleteMessage(chat_id=1234, message_id=2002), message="not allowed"
    )
    await drain(h)
    req = await request(h)
    p = h.vault.open_json(req.payload_cipher)
    assert req.status == "succeeded"
    assert p["dialog"]["messages"]["2001"]["cleanup"] == "expired"
    assert p["dialog"]["messages"]["2002"]["cleanup"] == "not_deletable"
    ids = {c.kwargs["message_id"] for c in h.bot.delete_message.call_args_list}
    assert 2001 not in ids and 9999 not in ids and p["dialog"]["final_message_id"] not in ids
    async with h.sessions() as s:
        assert (await s.get(WriteOperation, req.id)).status == "succeeded"
        jobs = list(await s.scalars(select(EventJob).where(EventJob.status != "done")))
        assert not jobs


async def test_failed_receipt_preserves_dialog_until_retry(db, proposal):
    h = await dialog_setup(db, proposal)
    original = h.bot.send_message.side_effect
    h.bot.send_message.side_effect = RuntimeError("synthetic transport failure")
    await h.flow.accept(message(1, "встреча"))
    for _ in range(20):
        async with h.sessions.begin() as s:
            await s.execute(
                update(EventJob).where(EventJob.status == "pending").values(run_at=now())
            )
        await h.worker.tick()
        if h.bot.send_message.await_count:
            break
    req = await request(h)
    assert req.status == "succeeded"
    assert not h.bot.delete_message.await_count
    assert not h.vault.open_json(req.payload_cipher).get("dialog", {}).get("final_message_id")
    h.bot.send_message.side_effect = original
    await drain(h)
    assert h.events.insert_calls == 1
    assert h.vault.open_json((await request(h)).payload_cipher)["dialog"]["final_message_id"]
    assert h.bot.delete_message.await_count


def test_year_uses_selected_timezone(proposal):
    p = simple_answer(
        proposal,
        "date",
        "23 ноября",
        timezone_name="Europe/Moscow",
        year_reference_at="2026-12-31T22:00:00+00:00",
    )
    assert p["date"] == "2027-11-23"


def test_very_long_series_still_has_receipt(proposal):
    req = SimpleNamespace(id="x" * 32, revision=1, status="succeeded")
    p = payload(proposal)
    p["resolved"].update(
        recurrence=["RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=2147483647"], has_unchecked=True
    )
    p["parsed"]["recurrence"] = {"weekdays": [0], "count": 2147483647, "until_date": None}
    assert "после 2147483647 встреч" in card(req, p)["text"]


async def test_notice_arriving_during_cleanup_is_not_lost(db, proposal):
    h = await dialog_setup(db, proposal)
    await h.flow.accept(message(1, "встреча"))
    inserted = False

    async def late_notice(**kwargs):
        nonlocal inserted
        if inserted:
            return True
        inserted = True
        async with h.sessions.begin() as s:
            row = await s.scalar(select(EventRequest))
            p = h.vault.open_json(row.payload_cipher)
            remember(p, 3001, "notice", now().isoformat())
            row.payload_cipher = h.vault.seal_json(p)
            await enqueue(s, row, "cleanup")
        return True

    h.bot.delete_message.side_effect = late_notice
    await drain(h)
    assert {c.kwargs["message_id"] for c in h.bot.delete_message.call_args_list} == {1001, 3001}
    p = h.vault.open_json((await request(h)).payload_cipher)
    assert p["dialog"]["messages"]["3001"]["cleanup"] == "deleted"


async def test_schedule_receipt_cleanup_requires_fresh_delivered_replacement(db, proposal):
    from app.db import ScheduleState
    from app.schedule import JOB_ID, wake_schedule

    h = await dialog_setup(db, proposal)
    await h.flow.accept(message(1, "встреча"))
    await drain(h)
    req = await request(h)
    original = h.vault.open_json(req.payload_cipher)
    final_id = original["dialog"]["final_message_id"]
    h.settings.schedule_enabled = True
    async with h.sessions.begin() as s:
        row = await s.get(EventRequest, req.id)
        p = h.vault.open_json(row.payload_cipher)
        await wake_schedule(s, h.settings)
        schedule_job = await s.get(EventJob, JOB_ID)
        schedule_job.run_at = now() + timedelta(days=1)
        p["dialog"]["messages"][str(final_id)]["sent_at"] = (
            now() - timedelta(minutes=1)
        ).isoformat()
        row.payload_cipher = h.vault.seal_json(p)
        await enqueue(s, row, "cleanup")
    await h.worker.tick()
    assert final_id not in {c.kwargs["message_id"] for c in h.bot.delete_message.call_args_list}
    async with h.sessions.begin() as s:
        s.add(
            ScheduleState(
                owner_id=h.settings.owner_telegram_id,
                payload_cipher=h.vault.seal_json(
                    {
                        "delivery": "delivered",
                        "last_success_at": now().isoformat(),
                        "unavailable": [],
                    }
                ),
            )
        )
        job = await s.get(EventJob, req.id + ":cleanup")
        job.run_at = now()
    await h.worker.tick()
    assert final_id in {c.kwargs["message_id"] for c in h.bot.delete_message.call_args_list}
