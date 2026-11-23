import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from app.calendar_choice import explicit_choice
from app.db import Calendar, Owner, bind_instance_owner
from app.google import SCOPES
from app.main import configure_telegram
from app.profile import LEGACY, PERSONAL
from app.schedule import next_schedule_tick
from tests.test_startup import configured_bot


def test_calendar_aliases_are_instance_specific():
    calendars = [{"id": 2, "title": "[леша] - personal"}, {"id": 8, "title": "основной"}]
    assert explicit_choice("личный", calendars, PERSONAL, 8) == 8
    assert explicit_choice("личный", calendars, PERSONAL) is None
    assert explicit_choice("личный", calendars, LEGACY) == 2


async def test_personal_oauth_and_saved_default(db):
    sessions, google, _, settings = db
    settings.instance_profile = "personal"
    calendars = [
        {"id": "mine", "primary": True, "summary": "мой основной", "accessRole": "owner"},
        {"id": "shared", "summary": "[леша] - personal", "accessRole": "writer"},
    ]
    async with sessions.begin() as s:
        await google.save_tokens(
            s,
            {"refresh_token": "test", "access_token": "token", "scope": " ".join(SCOPES)},
            calendars,
        )
        rows = {r.google_id: r for r in await s.scalars(select(Calendar))}
        owner = await s.get(Owner, settings.owner_telegram_id)
        assert owner.default_calendar_id == rows["mine"].id
        assert rows["mine"].busy and rows["mine"].section == "mine"
        assert not rows["shared"].busy
        owner.default_calendar_id = rows["shared"].id
        await google.save_tokens(
            s, {"access_token": "token2", "scope": " ".join(SCOPES)}, calendars
        )
        assert owner.default_calendar_id == rows["shared"].id


async def test_wrong_bot_token_cannot_replace_webhook(settings):
    settings.telegram_username = "different_test_bot"
    bot = configured_bot()
    bot.set_webhook = AsyncMock()
    with pytest.raises(RuntimeError, match="identity"):
        await configure_telegram(bot, settings)
    bot.set_webhook.assert_not_called()
    bot.set_my_name.assert_not_called()


async def test_concurrent_first_start_binds_database_to_one_owner(db):
    sessions, _, _, settings = db
    async with sessions.begin() as s:
        await s.execute(delete(Owner).where(Owner.id == settings.owner_telegram_id))

    async def start(owner_id):
        async with sessions.begin() as s:
            return (await bind_instance_owner(s, owner_id)).id

    results = await asyncio.gather(start(1234), start(5678), return_exceptions=True)
    (winner,) = (result for result in results if isinstance(result, int))
    (failure,) = (result for result in results if isinstance(result, RuntimeError))
    assert "different owner" in str(failure)
    assert await start(winner) == winner
    async with sessions() as s:
        assert (await s.scalars(select(Owner.id))).all() == [winner]


def test_custom_morning_tick():
    stamp = datetime(2026, 11, 23, 7, 18, 50, tzinfo=UTC)
    assert next_schedule_tick(stamp, "UTC", False, "07:19").minute == 19


async def test_webhook_registration_must_point_to_own_origin(settings):
    bot = configured_bot()
    bot.get_webhook_info.return_value.url = "https://other.example.com/telegram/webhook"
    with pytest.raises(RuntimeError, match="webhook"):
        await configure_telegram(bot, settings)


async def test_fresh_instance_waits_for_first_calendar_consent(db):
    from tests.test_schedule import setup

    pipe, handle, job, clock = await setup(db, connected=False)
    assert await handle(job) > clock[0]
    pipe.events.fresh_calendars.assert_not_awaited()
    pipe.bot.send_message.assert_not_awaited()


async def test_personal_schedule_hides_unassigned_sections(db):
    from tests.test_schedule import setup

    pipe, handle, job, _ = await setup(db)
    pipe.settings.instance_profile = "personal"
    await handle(job)
    body = pipe.bot.send_message.await_args.kwargs["text"]
    assert "моё расписание" in body
    assert "расписание оли" not in body and "домашний персонал" not in body
