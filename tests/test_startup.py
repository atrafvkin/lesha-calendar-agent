from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SetMyName
from aiogram.types import BotCommand

from app.main import configure_telegram
from app.telegram_ui import TEXT


def configured_bot():
    return SimpleNamespace(
        get_me=AsyncMock(return_value=SimpleNamespace(username="lesha_calendar_agent_bot")),
        get_my_name=AsyncMock(return_value=SimpleNamespace(name=TEXT["bot_name"])),
        get_my_commands=AsyncMock(
            return_value=[
                BotCommand(command="start", description=TEXT["command_start"]),
                BotCommand(command="menu", description=TEXT["labels"]["menu"]),
            ]
        ),
        set_my_name=AsyncMock(),
        set_my_commands=AsyncMock(),
        set_webhook=AsyncMock(),
        get_webhook_info=AsyncMock(
            return_value=SimpleNamespace(url="https://calendar.example.com/telegram/webhook")
        ),
    )


async def test_repeated_startup_does_not_spend_metadata_rate_limits(settings):
    bot = configured_bot()
    for _ in range(3):
        await configure_telegram(bot, settings)
    bot.set_my_name.assert_not_awaited()
    bot.set_my_commands.assert_not_awaited()
    assert bot.set_webhook.await_count == 3
    assert bot.set_webhook.call_args.kwargs["drop_pending_updates"] is False
    assert bot.set_webhook.call_args.kwargs["secret_token"] == "x" * 40


async def test_metadata_rate_limit_does_not_prevent_webhook(settings):
    bot = configured_bot()
    bot.get_my_name.return_value = SimpleNamespace(name="previous name")
    bot.set_my_name.side_effect = TelegramRetryAfter(
        method=SetMyName(name=TEXT["bot_name"]), message="rate limited", retry_after=86400
    )
    await configure_telegram(bot, settings)
    bot.set_my_name.assert_awaited_once()
    bot.set_webhook.assert_awaited_once()
