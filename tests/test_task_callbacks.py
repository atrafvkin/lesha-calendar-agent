import asyncio
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from aiogram.types import Message
from sqlalchemy import func, select

from app.db import TaskAccess, TelegramUpdate
from app.google import TASK_WRITE_SCOPES, GoogleProblem
from app.telegram_ui import TEXT, TelegramUI
from tests.test_google_tasks import setup_access
from tests.test_persistence import bot
from tests.test_security import incoming

ITEMS = [{"id": "selected", "title": "мои задачи"}]


def ui_for(db):
    sessions, google, vault, settings = db
    transport = bot()
    transport.edit_message_text.side_effect = echo
    return TelegramUI(settings, sessions, google, vault, transport)


def echo(*, chat_id, message_id, text, reply_markup, **kwargs):
    # A real aiogram API response binds a bot to every nested model.
    return Message.model_validate(
        {
            "message_id": message_id,
            "date": 1,
            "chat": {"id": chat_id, "type": "private"},
            "text": text,
            "reply_markup": reply_markup.model_dump(exclude_none=True),
        },
        context={"bot": Bot("12345:test")},
    )


def keyboard(ui):
    return ui.bot.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard


async def selected(ui):
    async with ui.sessions() as s:
        row = await s.get(TaskAccess, (1234, "account"))
        return ui.vault.open_json(row.lists_cipher)


async def test_ack_before_google_without_owner_or_row_lock(db, monkeypatch):
    await setup_access(db, True)
    ui = ui_for(db)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def slow_lists(token):
        ui.bot.answer_callback_query.assert_awaited_once_with("1", cache_time=0, request_timeout=2)
        entered.set()
        await finish.wait()
        return ITEMS

    monkeypatch.setattr("app.task_menu.task_lists", slow_lists)
    async with asyncio.timeout(5):
        click = asyncio.create_task(ui.handle(incoming(callback="tasks")))
        try:
            await entered.wait()
            ui.bot.edit_message_text.assert_not_awaited()
            async with ui.sessions.begin() as s:
                assert await s.scalar(select(func.pg_try_advisory_xact_lock(1234)))
                assert await s.get(TaskAccess, (1234, "account"), with_for_update={"nowait": True})
        finally:
            finish.set()
            await click
    assert keyboard(ui)[0][0].text.startswith("✅")


async def test_toggle_replay_stale_restart_and_delayed_edit(db, monkeypatch):
    await setup_access(db, True)
    ui = ui_for(db)
    lists = AsyncMock(return_value=ITEMS)
    monkeypatch.setattr("app.task_menu.task_lists", lists)
    await ui.handle(incoming(1, callback="tasks"))
    off = keyboard(ui)[0][0].callback_data
    assert len(off.encode()) <= 64
    ui.bot.edit_message_text.side_effect = OSError("temporary delivery failure")
    with pytest.raises(OSError):
        await ui.handle(incoming(2, callback=off))
    assert await selected(ui) == []
    ui.bot.edit_message_text.side_effect = echo
    await ui.handle(incoming(2, callback=off))
    on = keyboard(ui)[0][0].callback_data
    assert on.startswith("tasks:on:") and keyboard(ui)[0][0].text.startswith("☐")
    await ui.handle(incoming(3, callback=on))
    await ui.handle(incoming(4, callback=off))
    assert keyboard(ui)[0][0].text.startswith("✅") and await selected(ui) == ["selected"]
    assert lists.await_count == 1
    restarted = ui_for(db)
    await restarted.handle(incoming(3, callback=on))
    restarted.bot.edit_message_text.assert_not_awaited()
    await restarted.handle(incoming(6, callback="tasks"))
    await restarted.handle(incoming(5, callback=keyboard(restarted)[0][0].callback_data))
    assert restarted.bot.edit_message_text.await_count == 1 and lists.await_count == 2
    assert keyboard(restarted)[0][0].text.startswith("✅")
    async with ui.sessions() as s:
        saved = await s.get(TelegramUpdate, 3)
        receipt = ui.vault.open_json(saved.response_cipher)
        assert receipt["task_ack"] and receipt["task_edit"] == "edited"


@pytest.mark.parametrize("failure", ["tasks_access", "tasks_read"])
async def test_google_failure_actionable_preserves_selection(db, monkeypatch, failure):
    await setup_access(db, True)
    ui = ui_for(db)
    monkeypatch.setattr("app.task_menu.task_lists", AsyncMock(side_effect=GoogleProblem(failure)))
    await ui.handle(incoming(1, callback="tasks"))
    assert await selected(ui) == ["selected"]
    async with ui.sessions() as s:
        conn = await ui.google.connection(s)
        assert conn.status == "connected" and conn.account_calendar_id == "account"
        row = await s.get(TaskAccess, (1234, "account"))
        assert row.rollover_enabled == (failure == "tasks_read")
    if failure == "tasks_access":
        assert set(parse_qs(urlsplit(keyboard(ui)[0][0].url).query)["scope"][0].split()) == set(
            TASK_WRITE_SCOPES
        )
    else:
        assert keyboard(ui)[0][0].callback_data == "tasks"
        assert keyboard(ui)[1][0].callback_data == "tasks:reconnect_write"


async def test_legacy_visible_button_upgrades_once(db, monkeypatch):
    await setup_access(db, True)
    ui = ui_for(db)
    monkeypatch.setattr("app.task_menu.task_lists", AsyncMock(return_value=ITEMS))
    await ui.handle(incoming(1, callback="tasks"))
    legacy = keyboard(ui)[0][0].callback_data.rsplit(":", 1)[0]
    async with ui.sessions.begin() as s:
        old = await s.get(TelegramUpdate, 1)
        response = ui.vault.open_json(old.response_cipher)
        response["reply_markup"]["inline_keyboard"][0][0]["callback_data"] = legacy
        old.response_cipher = ui.vault.seal_json(response)
    await ui.handle(incoming(2, callback=legacy))
    assert await selected(ui) == ["selected"]
    assert TEXT["task_stale"] in ui.bot.edit_message_text.await_args.kwargs["text"]
    upgraded = keyboard(ui)[0][0].callback_data
    assert len(upgraded.split(":")) == 5
    await ui.handle(incoming(3, callback=upgraded))
    assert await selected(ui) == []
    await ui.handle(incoming(4, callback=legacy))
    assert await selected(ui) == []


async def test_account_changed_during_read_discards_old_catalogue(db, monkeypatch):
    await setup_access(db, True)
    ui = ui_for(db)

    async def changed(token):
        async with ui.sessions.begin() as s:
            conn = await ui.google.connection(s)
            conn.account_calendar_id = "other"
        return ITEMS

    monkeypatch.setattr("app.task_menu.task_lists", changed)
    await ui.handle(incoming(callback="tasks"))
    assert keyboard(ui)[0][0].callback_data == "tasks"
    assert await selected(ui) == ["selected"]
    await ui.handle(incoming(2, callback="tasks"))
    assert urlsplit(keyboard(ui)[0][0].url).hostname == "accounts.google.com"


async def test_empty_select_double_click_reopen_remove(db, monkeypatch):
    await setup_access(db, True)
    ui = ui_for(db)
    async with ui.sessions.begin() as s:
        row = await s.get(TaskAccess, (1234, "account"))
        row.lists_cipher = ui.vault.seal_json([])
    monkeypatch.setattr("app.task_menu.task_lists", AsyncMock(return_value=ITEMS))
    await ui.handle(incoming(1, callback="tasks"))
    on = keyboard(ui)[0][0].callback_data
    assert keyboard(ui)[0][0].text == "☐ мои задачи"
    assert "выбрано списков: 0" in ui.bot.edit_message_text.await_args.kwargs["text"]
    await asyncio.gather(ui.handle(incoming(2, callback=on)), ui.handle(incoming(3, callback=on)))
    assert await selected(ui) == ["selected"]
    assert keyboard(ui)[0][0].text == "✅ мои задачи"
    assert "выбрано списков: 1" in ui.bot.edit_message_text.await_args.kwargs["text"]
    async with ui.sessions() as s:
        receipts = [
            ui.vault.open_json((await s.get(TelegramUpdate, i)).response_cipher) for i in (2, 3)
        ]
        changed = [d for d in receipts if d.get("task_selection", {}).get("decision") == "changed"]
        assert len(changed) == 1
        assert changed[0]["task_selection"] == {
            "format": 5,
            "list_found": True,
            "generation_match": True,
            "before": 0,
            "after": 1,
            "decision": "changed",
        }
    reopened = ui_for(db)
    await reopened.handle(incoming(4, callback="tasks"))
    assert keyboard(reopened)[0][0].text == "✅ мои задачи"
    assert "выбрано списков: 1" in reopened.bot.edit_message_text.await_args.kwargs["text"]
    await reopened.handle(incoming(5, callback=keyboard(reopened)[0][0].callback_data))
    await reopened.handle(incoming(5, callback=on))
    assert keyboard(reopened)[0][0].text == "☐ мои задачи" and await selected(reopened) == []
    async with ui.sessions() as s:
        row = await s.get(TaskAccess, (1234, "account"))
        assert row.write_granted and row.rollover_enabled
        receipt = ui.vault.open_json((await s.get(TelegramUpdate, 5)).response_cipher)
        assert receipt["task_keyboard_confirmed"] is True


@pytest.mark.parametrize("outcome", ["uneditable", "edit_mismatch", "network_unconfirmed"])
async def test_failed_edit_recovers_once_after_restart(db, monkeypatch, outcome):
    await setup_access(db, True)
    ui = ui_for(db)
    monkeypatch.setattr("app.task_menu.task_lists", AsyncMock(return_value=ITEMS))
    await ui.handle(incoming(1, callback="tasks"))
    update = incoming(2, callback=keyboard(ui)[0][0].callback_data)
    ui.bot.edit_message_text.side_effect = OSError("lost")
    with pytest.raises(OSError):
        await ui.handle(update)
    assert await selected(ui) == []
    restarted = ui_for(db)
    if outcome == "uneditable":
        restarted.bot.edit_message_text.side_effect = TelegramBadRequest(
            method=EditMessageText(text="menu"), message="Bad Request: message to edit not found"
        )
    elif outcome == "network_unconfirmed":
        restarted.bot.edit_message_text.side_effect = OSError("lost")
    else:

        def mismatch(**kwargs):
            return echo(**{**kwargs, "reply_markup": keyboard_markup})

        keyboard_markup = ui.bot.edit_message_text.await_args_list[0].kwargs["reply_markup"]
        restarted.bot.edit_message_text.side_effect = mismatch
    await restarted.handle(update)
    await restarted.handle(update)
    restarted.bot.send_message.assert_awaited_once()
    prompt = restarted.bot.send_message.await_args.kwargs
    assert prompt["reply_markup"].inline_keyboard[0][0].callback_data == "tasks"
    assert prompt["text"] == TEXT["task_recover"]
    async with ui.sessions() as s:
        receipt = await s.get(TelegramUpdate, 2)
        d = ui.vault.open_json(receipt.response_cipher)
        assert receipt.status == "completed" and d["task_edit"] == outcome
        assert not d["task_keyboard_confirmed"] and d["recovery_message_id"] == 42
    restarted.bot.edit_message_text.side_effect = echo
    await restarted.handle(incoming(3, callback="tasks"))
    assert keyboard(restarted)[0][0].text == "☐ мои задачи"


async def test_slow_edit_cannot_overwrite_newer_selection(db, monkeypatch):
    await setup_access(db, True)
    ui = ui_for(db)
    monkeypatch.setattr("app.task_menu.task_lists", AsyncMock(return_value=ITEMS))
    await ui.handle(incoming(1, callback="tasks"))
    off = keyboard(ui)[0][0].callback_data
    entered, release = asyncio.Event(), asyncio.Event()
    shown = []

    async def delayed(**kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
        shown.append(kwargs["text"])
        return echo(**kwargs)

    ui.bot.edit_message_text.side_effect = delayed
    async with asyncio.timeout(10):
        first = asyncio.create_task(ui.handle(incoming(2, callback=off)))
        await entered.wait()
        assert await selected(ui) == []
        on = keyboard(ui)[0][0].callback_data
        second = asyncio.create_task(ui.handle(incoming(3, callback=on)))
        try:
            while not await selected(ui):
                await asyncio.sleep(0.01)
        finally:
            release.set()
        await asyncio.gather(first, second)
    assert "выбрано списков: 1" in shown[-1]
    ui.bot.send_message.assert_not_awaited()
