from copy import deepcopy
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.db import Calendar, EventRequest, WriteOperation
from app.event_cards import callback, card
from app.event_flow import EventFlow
from app.event_queue import Worker
from app.event_rules import simple_answer
from tests.test_event_flow import drain, request, setup
from tests.test_image_flow import image_setup
from tests.test_images import image_update
from tests.test_recurring_flow import recurring_setup
from tests.test_security import incoming
from tests.test_voice_flow import voice_setup, voice_update


@pytest.fixture
def before_november_23(monkeypatch):
    def clock():
        return datetime(2026, 11, 20, 9, tzinfo=UTC)

    monkeypatch.setattr("app.event_flow.now", clock)
    monkeypatch.setattr("app.event_images_inbox.now", clock)
    return clock


@pytest.mark.parametrize(
    "text", ["23.11.2026", "23 ноября 2026", "23.11.2026 в 13:00", "23 ноября 2026 в 13:00"]
)
def test_date_grammar(proposal, text):
    result = simple_answer(proposal, "date", text)
    assert result["date"] == "2026-11-23"
    assert result["date_precision"] == "explicit"
    if "13:00" in text:
        assert result["start_time"] == "13:00"


@pytest.mark.parametrize("text", ["15:30", "в 15:30"])
def test_time_grammar(proposal, text):
    assert simple_answer(proposal, "time", text)["start_time"] == "15:30"


def test_partial_date_never_invents_year(proposal):
    result = simple_answer(proposal, "date", "23 ноября в 13:00")
    assert result["date"] is None and result["partial_date"] == "23.11"
    assert result["start_time"] == "13:00"
    result = simple_answer(result, "date", "2026")
    assert result["date"] == "2026-11-23" and result["start_time"] == "13:00"


def test_relative_uses_answer_reference(proposal):
    result = simple_answer(
        proposal, "date", "завтра в 15:30", "2026-11-22T23:30:00+00:00", "Europe/Moscow"
    )
    assert result["date"] == "2026-11-24"
    assert simple_answer(proposal, "date", "завтра в 15:30", None) is None


@pytest.mark.parametrize("source", ["text", "image", "voice", "series"])
async def test_partial_then_full_restart_same_card_no_extra_gpt(
    db, proposal, source, before_november_23
):
    proposal.update(date=None, date_precision="unknown", start_time=None, exact_start=False)
    factory = {
        "text": setup,
        "image": image_setup,
        "voice": voice_setup,
        "series": recurring_setup,
    }[source]
    h = await factory(db, proposal)
    h.pipeline.clock = before_november_23
    proposal.update(date=None, date_precision="unknown", start_time=None, exact_start=False)
    if proposal.get("recurrence"):
        proposal["recurrence"]["start_mode"] = "not_before"
    if source == "image":
        # image_setup copied the original visual proposal before this reset.
        v, meta = h.parser.parse_images.return_value
        v.update(date=None, date_precision="unknown", start_time=None, exact_start=False)
        h.parser.parse_images.return_value = (v, meta)
    msg = (
        image_update()
        if source == "image"
        else voice_update()
        if source == "voice"
        else incoming(text="встреча")
    )
    await h.flow.accept(msg)
    await drain(h)
    old = await request(h)
    assert old.status == "awaiting"
    async with h.sessions() as s:
        before = [
            (c.id, c.section, c.busy, c.notify_changes) for c in await s.scalars(select(Calendar))
        ]
    answer = incoming(uid=2, text="23 ноября")
    await h.flow.accept(answer)
    await h.flow.accept(answer)
    await drain(h)
    req = await request(h)
    p = h.vault.open_json(req.payload_cipher)
    assert req.id == old.id and req.awaiting_field == "time" and not h.events.insert_calls
    assert p["parsed"]["start_time"] is None and p["parsed"]["date"].endswith("-11-23")
    assert "время" in card(req, p)["text"]
    assert "напиши ответ следующим сообщением" in card(req, p)["text"]
    h.flow = EventFlow(h.settings, h.sessions, h.vault)
    h.worker = Worker(h.sessions, h.pipeline)
    await h.flow.accept(incoming(uid=3, text="13:00"))
    await h.flow.accept(incoming(uid=4, callback=callback(old, "cancel")))
    await drain(h)
    req = await request(h)
    assert req.id == old.id and req.card_message_id == old.card_message_id
    assert req.status == "succeeded" and h.events.insert_calls == 1
    assert h.parser.parse.await_count == (0 if source == "image" else 1)
    if source == "image":
        assert h.parser.parse_images.await_count == 1
    async with h.sessions() as s:
        assert len(list(await s.scalars(select(WriteOperation)))) == 1
        assert before == [
            (c.id, c.section, c.busy, c.notify_changes) for c in await s.scalars(select(Calendar))
        ]


async def test_complex_unlinked_and_unrecognized_keep_budget_and_card(db, proposal):
    proposal.update(start_time=None, exact_start=False)
    h = await setup(db, proposal)
    await h.flow.accept(incoming(text="встреча без времени"))
    await drain(h)
    old = await request(h)
    h.parser.parse.return_value = (dict(proposal, intent="unsupported"), {})
    await h.flow.accept(incoming(uid=2, text="не знаю, подожди"))
    await drain(h)
    req = await request(h)
    assert req.status == "awaiting" and req.awaiting_field == "time"
    assert h.vault.open_json(req.payload_cipher)["parsed"] == proposal
    assert h.bot.send_message.await_count == 1
    corrected = deepcopy(proposal)
    corrected.update(start_time="17:00", exact_start=True)
    h.parser.parse.return_value = (corrected, {})
    await h.flow.accept(incoming(uid=3, text="начнём в пять вечера"))
    await drain(h)
    req = await request(h)
    assert req.status == "succeeded" and req.id == old.id
    assert h.parser.parse.await_count == 3
    assert h.parser.parse.call_args.args[0]["previous_draft"] == proposal


async def test_exhausted_budget_still_accepts_simple_and_commands(db, proposal):
    proposal.update(start_time=None, exact_start=False)
    h = await setup(db, proposal)
    await h.flow.accept(incoming(text="встреча"))
    await drain(h)
    old = await request(h)
    async with h.sessions.begin() as s:
        (await s.get(EventRequest, old.id)).parse_calls = 3
    await h.flow.accept(incoming(uid=2, text="не понимаю"))
    await drain(h)
    assert (await request(h)).awaiting_field == "time"
    await h.flow.accept(incoming(uid=3, text="/cancel"))
    assert (await request(h)).status == "cancelled"
    await h.flow.accept(incoming(uid=4, text="/new другая встреча"))
    await drain(h)
    assert (await request(h)).id != old.id
    await h.flow.accept(incoming(uid=5, text="в 15:30"))
    await drain(h)
    assert (await request(h)).status == "succeeded"


def test_relative_respects_explicit_event_timezone(proposal):
    proposal.update(timezone="America/New_York", timezone_explicit=True)
    result = simple_answer(
        proposal, "date", "завтра в 15:30", "2026-11-22T23:30:00+00:00", "Europe/Moscow"
    )
    assert result["date"] == "2026-11-23"


def test_yearless_series_cannot_use_nearest_start(proposal):
    from app.event_rules import NeedsField, resolve_draft
    from tests.test_recurring import series

    series(proposal, start_mode="nearest")
    proposal.update(date=None, date_precision="yearless", partial_date="23.11")
    with pytest.raises(NeedsField) as problem:
        resolve_draft(proposal, {}, [])
    assert problem.value.field == "date"


async def test_complex_answer_cannot_supply_an_unstated_year(db, proposal, before_november_23):
    h = await setup(db, proposal)
    h.pipeline.clock = before_november_23
    proposal.update(date=None, date_precision="unknown")
    await h.flow.accept(incoming(text="встреча без даты"))
    await drain(h)
    h.parser.parse.return_value = (
        dict(proposal, date="2035-11-23", date_precision="explicit", start_time="13:00"),
        {},
    )
    await h.flow.accept(incoming(uid=2, text="пожалуй, 23 ноября в час дня"))
    await drain(h)
    req = await request(h)
    p = h.vault.open_json(req.payload_cipher)
    assert req.status == "succeeded"
    assert p["parsed"]["date"].startswith(p["received_at"][:4])
    assert p["parsed"]["start_time"] == "13:00"
    assert h.events.insert_calls == 1


@pytest.mark.parametrize(
    "suffix,minutes",
    [("20 минут", 20), ("30 мин", 30), ("1 час", 60), ("2 часа", 120), ("3 ч", 180)],
)
def test_exact_time_and_duration_keeps_date(proposal, suffix, minutes):
    proposal.update(end_time="16:30", end_date="2026-11-22")
    original = deepcopy(proposal)
    result = simple_answer(proposal, "time", "в 06:10 на " + suffix)
    assert result["date"] == original["date"]
    assert result["start_time"] == "06:10" and result["exact_start"]
    assert result["duration_minutes"] == minutes
    assert result["end_time"] is None and result["end_date"] is None
    assert proposal == original


@pytest.mark.parametrize("answer", ["в 06:10 на 0 минут", "в 06:10 на 25 часов", "на 20 минут"])
def test_invalid_duration_is_not_silently_accepted(proposal, answer):
    assert simple_answer(proposal, "time", answer) is None


async def test_live_time_duration_answer_needs_no_second_parser_call(db, proposal):
    proposal.update(start_time=None, exact_start=False)
    h = await setup(db, proposal)
    await h.flow.accept(incoming(text="тест нового диалога 28 ноября"))
    await drain(h)
    req = await request(h)
    assert req.awaiting_field == "time"
    await h.flow.accept(incoming(uid=2, text="в 06:10 на 20 минут"))
    await drain(h)
    req = await request(h)
    p = h.vault.open_json(req.payload_cipher)
    assert req.status == "succeeded" and req.parse_calls == 1
    assert h.parser.parse.await_count == 1 and h.events.insert_calls == 1
    assert p["resolved"]["start"].endswith("T06:10:00+03:00")
    assert p["resolved"]["end"].endswith("T06:30:00+03:00")
