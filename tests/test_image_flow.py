import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.db import DraftRevision, EventJob, EventRequest, ImageGroup, Owner, WriteOperation, now
from app.event_cards import callback, card
from app.event_flow import EventFlow
from app.event_pipeline import EventPipeline
from app.event_queue import Worker
from app.images import ImageProblem
from app.parser import ParseProblem
from tests.test_event_flow import click, drain, request, setup
from tests.test_images import evidence, image_update, visual
from tests.test_security import incoming
from tests.test_voice_flow import voice_update


async def image_setup(db, proposal):
    h = await setup(db, proposal)
    h.settings.image_enabled = True
    h.settings.voice_enabled = True
    h.paths = []

    async def download(meta, path, remaining):
        h.paths.append(path)
        path.write_bytes(b"synthetic")
        return {"bytes": 9, "mime": meta["mime_type"], "width": 100, "height": 100}

    h.download = SimpleNamespace(download=AsyncMock(side_effect=download))
    h.parser.parse_images = AsyncMock(
        return_value=(
            visual(proposal),
            {"model": "mock-image", "usage": {"input_tokens": 100, "output_tokens": 50}},
        )
    )
    h.pipeline = EventPipeline(
        h.settings, h.sessions, h.vault, h.bot, h.parser, h.events, images=h.download
    )
    h.worker = Worker(h.sessions, h.pipeline)
    return h


async def ready_album(h):
    req = await request(h)
    async with h.sessions.begin() as s:
        row = await s.get(EventRequest, req.id)
        p = h.vault.open_json(row.payload_cipher)
        p["image_batches"][-1]["ready_at"] = (now() - timedelta(seconds=1)).isoformat()
        row.payload_cipher = h.vault.seal_json(p)
        job = await s.get(EventJob, f"{row.id}:{row.revision}:image")
        job.run_at = now()


@pytest.mark.parametrize("forward", [False, True])
async def test_photo_checkpoint_restart_duplicates_and_caption(db, proposal, forward):
    h = await image_setup(db, proposal)
    msg = image_update(caption="добавь это в primary", forward=forward)
    await asyncio.gather(*(h.flow.accept(msg) for _ in range(4)))
    for _ in range(5):
        await h.worker.tick()
        req = await request(h)
        if req.status == "checking":
            break
    assert req.status == "checking" and h.events.insert_calls == 0
    assert h.parser.parse.await_count == 0 and h.parser.parse_images.await_count == 1
    assert not any(p.exists() for p in h.paths)
    assert h.parser.parse_images.call_args.args[1][0]["caption"] == "добавь это в primary"
    async with h.sessions() as s:
        rev = await s.get(DraftRevision, (req.id, req.revision))
        assert h.vault.open_json(rev.payload_cipher)["usage"]["input_tokens"] == 100
    h.worker = Worker(h.sessions, h.pipeline)
    h.flow = EventFlow(h.settings, h.sessions, h.vault)
    await h.flow.accept(msg)
    await drain(h)
    assert (await request(h)).status == "succeeded" and h.events.insert_calls == 1
    assert h.download.download.await_count == 1
    assert h.parser.parse_images.await_count == 1


@pytest.mark.parametrize("count", [2, 3, 4, 5])
async def test_album_order_duplicate_and_collection_restart(db, proposal, count):
    h = await image_setup(db, proposal)
    messages = [
        image_update(uid=i, group="album-one", caption=str(i), mid=i) for i in range(1, count + 1)
    ]
    await h.flow.accept(messages[-1])
    assert (await request(h)).status == "image_collecting"
    # A worker before quiet time must wait, not seal or spend retry budget.
    for _ in range(3):
        await h.worker.tick()
    h.flow = EventFlow(h.settings, h.sessions, h.vault)
    h.worker = Worker(h.sessions, h.pipeline)
    for msg in reversed(messages[:-1]):
        await h.flow.accept(msg)
    await h.flow.accept(messages[0])
    # Same message, different update id: still one member.
    await h.flow.accept(image_update(uid=40, group="album-one", mid=1))
    await ready_album(h)
    await drain(h)
    assert (await request(h)).status == "succeeded"
    assert h.parser.parse_images.await_count == 1 and h.events.insert_calls == 1
    assert [p["caption"] for p in h.parser.parse_images.call_args.args[1]] == [
        str(i) for i in range(1, count + 1)
    ]
    assert h.download.download.await_count == count
    async with h.sessions() as s:
        assert len(list(await s.scalars(select(EventRequest)))) == 1
        assert len(list(await s.scalars(select(ImageGroup)))) == 1


@pytest.mark.parametrize(
    "case,error",
    [
        ("count", "image_limit"),
        ("size", "image_size"),
        ("total", "image_total"),
        ("format", "image_format"),
    ],
)
async def test_reject_whole_album_without_downloading(db, proposal, case, error):
    h = await image_setup(db, proposal)
    for i in range(1, 7 if case == "count" else 5 if case == "total" else 3):
        doc = {"file_name": "x.png", "mime_type": "image/png"}
        if case == "format" and i == 2:
            doc = {"file_name": "x.pdf", "mime_type": "application/pdf"}
        size = 10_000_001 if case == "size" else 8_000_000 if case == "total" else 100
        await h.flow.accept(image_update(uid=i, group="oversize", document=doc, size=size))
    await drain(h)
    req = await request(h)
    assert req.status == "error" and h.vault.open_json(req.payload_cipher)["error"] == error
    h.download.download.assert_not_awaited()
    h.parser.parse_images.assert_not_awaited()
    assert h.events.insert_calls == 0


@pytest.mark.parametrize("status", ["multiple", "unsupported"])
async def test_non_event_or_multiple_is_never_written(db, proposal, status):
    proposal["intent"] = status
    h = await image_setup(db, proposal)
    await h.flow.accept(image_update())
    await drain(h)
    assert (await request(h)).status == "unsupported" and h.events.insert_calls == 0


@pytest.mark.parametrize("unclear", ["time", "date", "weekday"])
async def test_unclear_fields_and_weekday_need_clarification(db, proposal, unclear):
    if unclear == "time":
        proposal.update(
            start_time=None,
            exact_start=False,
            ambiguities=["Время встречи не указано; на изображении написано «Время: уточнить»."],
        )
    elif unclear == "date":
        proposal.update(date=None, date_precision="unknown")
    else:
        proposal["weekday"] = 0  # 2035-11-21 is Wednesday.
    h = await image_setup(db, proposal)
    raw, meta = h.parser.parse_images.return_value
    if unclear == "date":
        raw["date"] = None  # setup chooses a future date for ordinary tests.
        raw["date_evidence"] = evidence(
            source="pixels", image_index=0, excerpt="завтра", precision="relative", relative_days=1
        )
    await h.flow.accept(image_update())
    await drain(h)
    req = await request(h)
    assert req.status == "awaiting" and h.events.insert_calls == 0
    assert req.awaiting_field == ("time" if unclear == "time" else "date")
    await h.flow.accept(incoming(uid=2, text="16:20" if unclear == "time" else "2035-11-22"))
    await drain(h)
    assert (await request(h)).status == "succeeded" and h.parser.parse_images.await_count == 1


async def test_image_reply_then_plain_voice_or_text_keeps_single_pipeline(db, proposal):
    proposal.update(start_time=None, exact_start=False)
    h = await image_setup(db, proposal)
    await h.flow.accept(incoming(text="встреча 21 ноября 2035, primary"))
    await drain(h)
    req = await request(h)
    await h.flow.accept(image_update(uid=2))
    await drain(h)
    h.parser.parse_images.assert_not_awaited()
    assert (await request(h)).revision == req.revision
    raw, meta = h.parser.parse_images.return_value
    raw.update(start_time="16:20", exact_start=True)
    await h.flow.accept(image_update(uid=3, reply=req.card_message_id))
    await drain(h)
    assert (await request(h)).status == "succeeded" and h.parser.parse_images.await_count == 1


async def test_image_missing_time_voice_answer_preserves_transcript(db, proposal):
    from pydantic import SecretStr

    from app.event_voice import VoicePipeline

    proposal.update(start_time=None, exact_start=False)
    h = await image_setup(db, proposal)
    h.settings.openai_api_key = SecretStr("synthetic")

    async def download(meta, path):
        path.write_bytes(b"audio")
        return {"bytes": 5, "duration_seconds": 1, "extension": "ogg", "mime": "audio/ogg"}

    speech = SimpleNamespace(
        download=AsyncMock(side_effect=download),
        transcribe=AsyncMock(return_value=("16:20", {"usage": {}})),
    )
    h.pipeline.voice = VoicePipeline(h.pipeline, speech)
    await h.flow.accept(image_update())
    await drain(h)
    await h.flow.accept(voice_update(uid=2))
    await drain(h)
    req = await request(h)
    assert req.status == "succeeded" and h.parser.parse_images.await_count == 1
    buttons = card(req, h.vault.open_json(req.payload_cipher))["reply_markup"]["inline_keyboard"]
    assert any("transcript" in b["callback_data"] for row in buttons for b in row)


async def test_cancel_during_analysis_and_stale_callback(db, proposal):
    h = await image_setup(db, proposal)
    entered, release = asyncio.Event(), asyncio.Event()
    result = h.parser.parse_images.return_value

    async def delayed(*args):
        entered.set()
        await release.wait()
        return result

    h.parser.parse_images.side_effect = delayed
    await h.flow.accept(image_update())
    # Render card, then claim the image job.
    await h.worker.tick()
    task = asyncio.create_task(h.worker.tick())
    await asyncio.wait_for(entered.wait(), 3)
    old = await request(h)
    await h.flow.accept(incoming(uid=2, text="/cancel"))
    release.set()
    await task
    await h.flow.accept(incoming(uid=3, callback=callback(old, "cancel")))
    await drain(h)
    assert (await request(h)).status == "cancelled"
    assert not any(p.exists() for p in h.paths) and h.events.insert_calls == 0
    async with h.sessions() as s:
        assert not list(await s.scalars(select(DraftRevision)))


async def test_late_album_member_fences_analysis_and_never_creates_another(db, proposal):
    h = await image_setup(db, proposal)
    await h.flow.accept(image_update(group="late"))
    await ready_album(h)
    entered, release = asyncio.Event(), asyncio.Event()
    result = h.parser.parse_images.return_value

    async def delayed(*args):
        entered.set()
        await release.wait()
        return result

    h.parser.parse_images.side_effect = delayed
    await h.worker.tick()
    task = asyncio.create_task(h.worker.tick())
    await asyncio.wait_for(entered.wait(), 3)
    await h.flow.accept(image_update(uid=2, group="late"))
    release.set()
    await task
    await drain(h)
    assert (await request(h)).status == "error" and h.events.insert_calls == 0
    await h.flow.accept(incoming(uid=3, text="/cancel"))
    await h.flow.accept(image_update(uid=4, group="late"))
    await drain(h)
    async with h.sessions() as s:
        assert len(list(await s.scalars(select(EventRequest)))) == 1


async def test_late_member_after_success_and_unknown_write_reconcile(db, proposal):
    h = await image_setup(db, proposal)
    h.events.lost_reply = True
    await h.flow.accept(image_update(group="written"))
    await ready_album(h)
    await drain(h)
    req = await request(h)
    assert req.status == "succeeded" and h.events.insert_calls == 1
    await h.flow.accept(image_update(uid=2, group="written"))
    await drain(h)
    h.worker = Worker(h.sessions, h.pipeline)
    await drain(h)
    assert h.events.insert_calls == 1 and h.parser.parse_images.await_count == 1
    async with h.sessions() as s:
        assert len(list(await s.scalars(select(EventRequest)))) == 1
        assert (await s.get(WriteOperation, req.id)).status == "succeeded"


async def test_api_failures_bounded_and_temp_files_deleted(db, proposal):
    h = await image_setup(db, proposal)
    h.parser.parse_images.side_effect = ParseProblem("api_error")
    await h.flow.accept(image_update())
    await drain(h)
    req = await request(h)
    p = h.vault.open_json(req.payload_cipher)
    assert req.status == "error" and not p["retryable"]
    assert p["image_batches"][0]["calls"] == 2
    assert h.parser.parse_images.await_count == 2 and not any(p.exists() for p in h.paths)
    await click(h, req, "retry", uid=2)
    assert h.parser.parse_images.await_count == 2


async def test_invalid_download_never_calls_model(db, proposal):
    h = await image_setup(db, proposal)
    h.download.download.side_effect = ImageProblem("image_invalid")
    await h.flow.accept(image_update())
    await drain(h)
    assert (await request(h)).status == "error"
    h.parser.parse_images.assert_not_awaited()
    assert not any(p.exists() for p in h.paths)


async def test_admission_before_download_for_owner_mode_active_and_menu(db, proposal):
    h = await image_setup(db, proposal)
    await h.flow.accept(image_update(owner=9876))
    await h.flow.accept(image_update(uid=2, chat=-1234, chat_type="group"))
    h.settings.image_enabled = False
    await h.flow.accept(image_update(uid=3))
    h.settings.image_enabled = True
    h.settings.event_write_mode = "off"
    await h.flow.accept(image_update(uid=4))
    h.settings.event_write_mode = "owner"
    async with h.sessions.begin() as s:
        owner = await s.get(Owner, 1234)
        owner.edit_calendar_id, owner.edit_expires_at = 1, now() + timedelta(minutes=5)
    assert not await h.flow.accept(image_update(uid=5))
    await drain(h)
    h.download.download.assert_not_awaited()
    async with h.sessions() as s:
        assert not list(await s.scalars(select(EventRequest)))


async def test_image_weekly_series_and_conflict_actions(db, proposal):
    proposal.update(
        intent="recurring",
        recurrence={
            "frequency": "weekly",
            "interval": 1,
            "weekdays": [2],
            "start_mode": "exact",
            "until_date": None,
            "until_precision": "unknown",
            "count": 3,
            "exclusions": False,
        },
    )
    h = await image_setup(db, proposal)
    h.settings.recurring_enabled = True
    h.events.overlaps = [
        {
            "key": "synthetic-overlap",
            "calendar": "primary",
            "summary": "занято",
            "start": "2035-11-21T15:00:00+03:00",
            "end": "2035-11-21T17:00:00+03:00",
        }
    ]
    await h.flow.accept(image_update())
    await drain(h)
    req = await request(h)
    assert req.status == "conflict"
    buttons = card(req, h.vault.open_json(req.payload_cipher))["reply_markup"]["inline_keyboard"]
    actions = [b["callback_data"].split(":")[-1] for row in buttons for b in row]
    assert all(a in actions for a in ("anyway", "time", "cancel"))
    await click(h, req, "anyway", uid=2)
    assert (await request(h)).status == "succeeded"
    assert h.events.insert_calls == 1 and h.parser.parse_images.await_count == 1
    assert list(h.events.saved.values())[0]["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=WE;COUNT=3"]
