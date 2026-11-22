from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage
from sqlalchemy import select

from app import unread
from app.calendar_sync import projection, render_changes
from app.db import UnreadItem
from tests.test_calendar_sync import event


def test_concrete_diff_and_no_technical_noise():
    before = projection(event(description="старое", location="дом"))
    after_event = event(description="новое <описание>", location="офис")
    after_event["summary"] = "новое название"
    after = projection(after_event)
    text = render_changes(
        {"a": dict(before=before, after=after, calendar="личный")}, "Europe/Moscow"
    )
    assert "дом → офис" in text
    assert "старое → новое &lt;описание&gt;" in text
    assert "встреча &lt;тест&gt; → новое название" in text
    assert "28 ноября (суббота)" in text and "+0300" not in text
    assert projection(event(etag="a", updated="a")) == projection(event(etag="b", updated="b"))


async def test_unread_survives_morning_and_reopened_view(db):
    sessions, _, vault, settings = db
    pipe = SimpleNamespace(
        sessions=sessions,
        vault=vault,
        settings=settings,
        bot=SimpleNamespace(delete_message=AsyncMock(), edit_message_text=AsyncMock()),
    )
    yesterday = datetime(2026, 11, 21, 15, tzinfo=UTC)
    async with sessions.begin() as s:
        s.add(
            UnreadItem(
                id="a",
                owner_id=1234,
                kind="changes",
                created_at=yesterday,
                payload_cipher=vault.seal_json(dict(messages={"10": "visible"}, changes={})),
            )
        )
    async with sessions() as s:
        assert (await unread.schedule_markup(s, 1234))["inline_keyboard"][0][0][
            "text"
        ] == "изменения · 1"
    await unread.archive(pipe, "Europe/Moscow", "2026-11-22", yesterday + timedelta(days=1))
    await unread.cleanup(pipe)
    pipe.bot.delete_message.assert_awaited_once()
    async with sessions.begin() as s:
        item = await s.get(UnreadItem, "a")
        assert item.archived and item.read_at is None
        await unread.register_view(s, "a", 20, vault)
    await unread.archive(pipe, "Europe/Moscow", "2026-11-22", yesterday + timedelta(days=1))
    await unread.cleanup(pipe)
    assert pipe.bot.delete_message.await_count == 1
    async with sessions.begin() as s:
        (await s.get(UnreadItem, "a")).read_at = yesterday + timedelta(days=1)
    await unread.cleanup(pipe)
    assert pipe.bot.delete_message.await_count == 2
    async with sessions() as s:
        assert await unread.count(s, 1234) == 0


async def test_old_message_folds_without_false_delete(db):
    sessions, _, vault, settings = db
    pipe = SimpleNamespace(
        sessions=sessions,
        vault=vault,
        settings=settings,
        bot=SimpleNamespace(
            delete_message=AsyncMock(
                side_effect=TelegramBadRequest(
                    method=DeleteMessage(chat_id=1234, message_id=30),
                    message="message can't be deleted",
                )
            ),
            edit_message_text=AsyncMock(),
        ),
    )
    async with sessions.begin() as s:
        s.add(
            UnreadItem(
                id="b",
                owner_id=1234,
                kind="changes",
                read_at=datetime.now(UTC),
                payload_cipher=vault.seal_json(dict(messages={"30": "visible"})),
            )
        )
    await unread.cleanup(pipe)
    async with sessions() as s:
        item = await s.scalar(select(UnreadItem))
        assert vault.open_json(item.payload_cipher)["messages"]["30"] == "folded"
    pipe.bot.edit_message_text.assert_awaited_once()


def test_diff_shows_changed_tail_and_fits_html_limit():
    before = projection(event(description="x" * 5000 + "старое", location="дом"))
    after = projection(
        event(
            description="x" * 5000 + "новое",
            location="офис",
            recurrence=["RRULE:FREQ=WEEKLY;BYDAY=MO,FR"],
        )
    )
    text = render_changes(
        {"a": dict(before=before, after=after, calendar="личный")}, "Europe/Moscow"
    )
    assert "старое" in text and "новое" in text
    assert "RRULE" not in text and "еженедельно" in text and len(text) < 4096
