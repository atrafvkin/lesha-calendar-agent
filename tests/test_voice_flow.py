import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.types import Update
from pydantic import SecretStr

from app.db import EventRequest, Owner, WriteOperation, now
from app.event_cards import card
from app.event_flow import EventFlow
from app.event_pipeline import EventPipeline
from app.event_queue import Worker
from app.voice import VoiceProblem
from tests.test_event_flow import click, drain, request, setup
from tests.test_security import incoming


def voice_update(uid=1, *, duration=5, size=100, reply=False, forwarded=None, **kwargs):
    data = incoming(uid=uid, text="", **kwargs).model_dump(mode="json", exclude_none=True)
    msg = data["message"]
    msg.pop("text", None)
    msg["message_id"] = 100 + uid
    msg["voice"] = {
        "file_id": "same-reusable-file",
        "file_unique_id": "unique",
        "duration": duration,
        "file_size": size,
        "mime_type": "audio/ogg",
    }
    if reply:
        msg["reply_to_message"] = incoming().message.model_dump(mode="json", exclude_none=True)
    if forwarded:
        msg["forward_origin"] = {
            "type": "hidden_user",
            "sender_user_name": "synthetic",
            "date": forwarded.isoformat(),
        }
    return Update.model_validate(data)


async def voice_setup(db, proposal, transcript="синтетическая встреча 21 ноября 2035 в 15:30"):
    h = await setup(db, proposal)
    h.settings.voice_enabled = True
    h.settings.openai_api_key = SecretStr("synthetic-test-key")
    h.paths = []

    async def download(meta, path):
        h.paths.append(path)
        path.write_bytes(b"synthetic-audio")
        return {"bytes": 15, "duration_seconds": 5, "extension": "ogg", "mime": "audio/ogg"}

    h.speech = SimpleNamespace(
        download=AsyncMock(side_effect=download),
        transcribe=AsyncMock(
            return_value=(transcript, {"model": "gpt-transcribe", "usage": {"seconds": 5}})
        ),
    )
    h.pipeline = EventPipeline(
        h.settings, h.sessions, h.vault, h.bot, h.parser, h.events, voice=h.speech
    )
    h.worker = Worker(h.sessions, h.pipeline)
    return h


async def test_duplicate_restart_after_transcript_never_repays(db, proposal):
    h = await voice_setup(db, proposal)
    update = voice_update()
    await asyncio.gather(*(h.flow.accept(update) for _ in range(4)))
    assert h.speech.download.await_count == 0
    for _ in range(5):
        await h.worker.tick()
        if (await request(h)).status == "voice_ready":
            break
    req = await request(h)
    assert req.status == "voice_ready" and h.parser.parse.await_count == 0
    p = h.vault.open_json(req.payload_cipher)
    assert p["voices"][0]["transcript"] and p["voices"][0]["calls"] == 1
    assert p["voices"][0]["result"]["usage"] == {"seconds": 5}
    assert not any(path.exists() for path in h.paths)
    h.pipeline = EventPipeline(
        h.settings, h.sessions, h.vault, h.bot, h.parser, h.events, voice=h.speech
    )
    h.worker = Worker(h.sessions, h.pipeline)
    h.flow = EventFlow(h.settings, h.sessions, h.vault)
    await h.flow.accept(update)
    await drain(h)
    req = await request(h)
    assert req.status == "succeeded" and h.events.insert_calls == 1
    assert h.speech.transcribe.await_count == h.parser.parse.await_count == 1
    # Display-only callbacks work on completed requests and preserve revision.
    await click(h, req, "transcript.0", uid=20)
    shown = await request(h)
    assert (
        shown.revision == req.revision
        and "распознанный текст" in card(shown, h.vault.open_json(shown.payload_cipher))["text"]
    )
    await click(h, shown, "transcript_back", uid=21)
    # Same file, different intentional update is a new request and speech call.
    await h.flow.accept(voice_update(uid=2))
    await drain(h)
    assert h.speech.transcribe.await_count == 2 and h.events.insert_calls == 2


async def test_admission_before_download_for_access_limits_and_pending_work(db, proposal):
    h = await voice_setup(db, proposal)
    for msg in [
        voice_update(owner=4321),
        voice_update(uid=2, chat=-1, chat_type="group"),
        voice_update(uid=3, duration=301),
        voice_update(uid=4, size=20_000_001),
    ]:
        await h.flow.accept(msg)
    h.settings.voice_enabled = False
    await h.flow.accept(voice_update(uid=5))
    h.settings.voice_enabled = True
    async with h.sessions.begin() as s:
        owner = await s.get(Owner, 1234)
        owner.edit_calendar_id = 1
        owner.edit_expires_at = now() + timedelta(minutes=5)
    assert not await h.flow.accept(voice_update(uid=6))
    async with h.sessions.begin() as s:
        (await s.get(Owner, 1234)).edit_calendar_id = None
    await drain(h)
    assert await request(h) is None and h.speech.download.await_count == 0
    await h.flow.accept(incoming(uid=7, text="встреча"))
    await h.flow.accept(voice_update(uid=8))  # parsing is not a clarification slot
    await drain(h)
    req = await request(h)
    async with h.sessions.begin() as s:
        (await s.get(EventRequest, req.id)).status = "uncertain"
        (await s.get(WriteOperation, req.id)).status = "attempted"
    await h.flow.accept(voice_update(uid=9))
    assert h.speech.download.await_count == 0


async def test_voice_simple_answer_has_one_parse_and_snapshot(db, proposal):
    proposal.update(start_time=None, exact_start=False)
    h = await voice_setup(db, proposal)
    await h.flow.accept(voice_update())
    await drain(h)
    initial = await request(h)
    assert initial.status == "awaiting"
    async with h.sessions.begin() as s:
        (await s.get(Owner, 1234)).timezone = "Europe/Berlin"
    h.speech.transcribe.return_value = ("пятнадцать тридцать", {"usage": {"seconds": 2}})
    await h.flow.accept(voice_update(uid=2))
    await drain(h)
    req = await request(h)
    p = h.vault.open_json(req.payload_cipher)
    assert req.status == "succeeded" and req.card_message_id == initial.card_message_id
    assert h.parser.parse.await_count == 1 and h.speech.transcribe.await_count == 2
    assert p["resolved"]["timezone"] == "Europe/Moscow"
    assert p["resolved"]["start"].endswith("15:30:00+03:00")


async def test_unlinked_complex_voice_preserves_draft_reply_can_reparse(db, proposal):
    proposal.update(start_time=None, exact_start=False)
    h = await voice_setup(db, proposal)
    await h.flow.accept(incoming(text="встреча без времени"))
    await drain(h)
    old = await request(h)
    previous = h.vault.open_json(old.payload_cipher)["parsed"]
    h.speech.transcribe.return_value = ("перенеси на завтра в пятнадцать тридцать", {})
    await h.flow.accept(voice_update(uid=2))
    await drain(h)
    req = await request(h)
    p = h.vault.open_json(req.payload_cipher)
    assert req.status == "awaiting" and p["parsed"] == previous
    assert p["reason"] == "voice_reply" and h.parser.parse.await_count == 1
    draft = deepcopy(previous)
    original = datetime(2035, 11, 20, 12, tzinfo=UTC)
    draft.update(start_time="15:30", exact_start=True, date="2035-11-21", date_precision="relative")
    h.parser.parse.return_value = (draft, {})
    await h.flow.accept(voice_update(uid=3, reply=True, forwarded=original))
    await drain(h)
    req = await request(h)
    assert req.status == "succeeded" and h.parser.parse.await_count == 2
    ctx = h.parser.parse.call_args.args[0]
    assert ctx["reference_at"] == original.isoformat() and ctx["origin_kind"] == "forward"


async def test_forward_relative_date_and_series_keep_original_source(db, proposal):
    original = datetime(2035, 11, 20, 12, tzinfo=UTC)
    proposal.update(date_precision="relative")
    h = await voice_setup(db, proposal, transcript="завтра в 15:30 встреча")
    await h.flow.accept(voice_update(forwarded=original))
    await drain(h)
    req = await request(h)
    assert req.status == "succeeded"
    ctx = h.parser.parse.call_args.args[0]
    assert ctx["source_kind"] == "voice" and ctx["origin_kind"] == "forward"
    assert ctx["reference_at"] == original.isoformat()
    h.settings.recurring_enabled = True
    rule = {
        "frequency": "weekly",
        "interval": 1,
        "weekdays": [2],
        "start_mode": "nearest",
        "until_date": None,
        "until_precision": "unknown",
        "count": 3,
        "exclusions": False,
    }
    series = deepcopy(proposal)
    series.update(intent="recurring", date=None, date_precision="unknown", recurrence=rule)
    h.parser.parse.return_value = (series, {})
    h.speech.transcribe.return_value = ("каждую среду в 15:30 всего 3 встречи", {})
    await h.flow.accept(voice_update(uid=2, forwarded=original))
    await drain(h)
    assert (await request(h)).status == "succeeded"
    assert "COUNT=3" in list(h.events.saved.values())[-1]["recurrence"][0]


async def test_cancel_during_speech_fences_late_reply_and_cleans_file(db, proposal):
    h = await voice_setup(db, proposal)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        started.set()
        await release.wait()
        return "встреча 21 ноября 2035 в 15:30", {}

    h.speech.transcribe.side_effect = delayed
    await h.flow.accept(voice_update())
    # Consume the earlier card job, then hold the speech job outside a DB transaction.
    await h.worker.tick()
    pending = asyncio.create_task(h.worker.tick())
    await asyncio.wait_for(started.wait(), 2)
    await h.flow.accept(incoming(uid=2, text="/cancel"))
    release.set()
    await pending
    await drain(h)
    assert (await request(h)).status == "cancelled"
    assert h.parser.parse.await_count == 0 and h.events.insert_calls == 0
    assert not any(p.exists() for p in h.paths)


async def test_empty_error_and_speech_retry_budgets_do_not_break_text(db, proposal):
    h = await voice_setup(db, proposal, transcript="[неразборчиво]")
    await h.flow.accept(voice_update())
    await drain(h)
    assert (await request(h)).status == "error" and h.parser.parse.await_count == 0
    await h.flow.accept(incoming(uid=2, text="/cancel"))
    h.speech.transcribe.side_effect = VoiceProblem("voice_unavailable", True)
    await h.flow.accept(voice_update(uid=3))
    await drain(h)
    req = await request(h)
    p = h.vault.open_json(req.payload_cipher)
    assert req.status == "error" and p["voices"][0]["calls"] == 2
    assert h.speech.transcribe.await_count == 3
    assert not any(p.exists() for p in h.paths)
    await h.flow.accept(incoming(uid=4, text="/new встреча 21 ноября 2035 в 15:30"))
    await drain(h)
    assert (await request(h)).status == "succeeded" and h.events.insert_calls == 1


async def test_transcript_command_is_data_not_menu_or_cancel(db, proposal):
    proposal.update(intent="unsupported")
    h = await voice_setup(db, proposal, transcript="/cancel")
    await h.flow.accept(voice_update())
    await drain(h)
    req = await request(h)
    assert req.status == "unsupported" and h.parser.parse.await_count == 1
    assert h.parser.parse.call_args.args[0]["text"] == "/cancel"
    assert h.events.insert_calls == 0
