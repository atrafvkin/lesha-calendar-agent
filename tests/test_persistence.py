import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from sqlalchemy import select

from app.db import Calendar, GoogleConnection, OAuthState, Owner, TelegramUpdate, now
from app.google import CALENDAR_URL, SCOPES, TOKEN_URL, GoogleProblem
from app.security import state_digest
from app.telegram_ui import TelegramUI
from tests.test_security import incoming


def bot():
    return SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=42)),
        edit_message_text=AsyncMock(),
        answer_callback_query=AsyncMock(),
    )


async def test_duplicate_and_restart_preserve_timezone(db):
    sessions, google, vault, settings = db
    transport = bot()
    ui = TelegramUI(settings, sessions, google, vault, transport)
    update = incoming(callback="tz:Europe/Berlin")
    await asyncio.gather(ui.handle(update), ui.handle(update))
    assert transport.edit_message_text.await_count == 1
    restarted = TelegramUI(settings, sessions, google, vault, bot())
    await restarted.handle(update)
    async with sessions() as s:
        assert (await s.get(Owner, 1234)).timezone == "Europe/Berlin"
        assert (await s.get(TelegramUpdate, 1)).status == "completed"
    assert restarted.bot.edit_message_text.await_count == 0


async def test_failed_delivery_retries_without_reapplying_action(db):
    sessions, google, vault, settings = db
    transport = bot()
    transport.edit_message_text.side_effect = RuntimeError("network interruption")
    ui = TelegramUI(settings, sessions, google, vault, transport)
    update = incoming(callback="tz:Europe/Berlin")
    with pytest.raises(RuntimeError):
        await ui.handle(update)
    async with sessions.begin() as s:
        assert (await s.get(TelegramUpdate, 1)).status == "prepared"
        owner = await s.get(Owner, 1234)
        owner.timezone = "Europe/Moscow"
    transport.edit_message_text.side_effect = None
    await ui.handle(update)
    async with sessions() as s:
        assert (await s.get(Owner, 1234)).timezone == "Europe/Moscow"
        assert (await s.get(TelegramUpdate, 1)).status == "completed"


async def test_failed_render_rolls_back_and_is_retryable(db):
    sessions, google, vault, settings = db
    ui = TelegramUI(settings, sessions, google, vault, bot())
    original = ui.render

    async def failing(session, owner, update):
        owner.timezone = "Europe/Berlin"
        raise RuntimeError("interrupted before commit")

    ui.render = failing
    with pytest.raises(RuntimeError):
        await ui.handle(incoming())
    async with sessions() as s:
        assert await s.get(TelegramUpdate, 1) is None
        assert (await s.get(Owner, 1234)).timezone == "Europe/Moscow"
    ui.render = original
    await ui.handle(incoming())
    assert ui.bot.send_message.await_count == 1


async def test_outsider_creates_no_state_or_reply(db):
    sessions, google, vault, settings = db
    ui = TelegramUI(settings, sessions, google, vault, bot())
    await ui.handle(incoming(owner=999, callback="google"))
    async with sessions() as s:
        assert await s.get(TelegramUpdate, 1) is None
        assert not (await s.scalars(select(OAuthState))).all()
    ui.bot.send_message.assert_not_awaited()
    ui.bot.edit_message_text.assert_not_awaited()


async def test_oauth_state_ttl_owner_once_and_pkce(db):
    sessions, google, vault, settings = db
    async with sessions.begin() as s:
        url = await google.authorization_url(s)
    query = parse_qs(urlsplit(url).query)
    state = query["state"][0]
    assert query["code_challenge_method"] == ["S256"]
    assert query["access_type"] == ["offline"]
    assert set(query["scope"][0].split()) == set(SCOPES)
    async with sessions.begin() as s:
        verifier = await google.consume_state(s, state)
        assert len(verifier) >= 43
    async with sessions.begin() as s:
        with pytest.raises(GoogleProblem, match="invalid_state"):
            await google.consume_state(s, state)
    async with sessions.begin() as s:
        url = await google.authorization_url(s)
        state = parse_qs(urlsplit(url).query)["state"][0]
        await s.flush()
        row = await s.get(OAuthState, state_digest(state))
        row.expires_at = now() - timedelta(seconds=1)
    async with sessions.begin() as s:
        with pytest.raises(GoogleProblem, match="invalid_state"):
            await google.consume_state(s, state)
    async with sessions.begin() as s:
        s.add(Owner(id=777))
        await s.flush()
        s.add(
            OAuthState(
                state_hash=state_digest("foreign"),
                owner_id=777,
                verifier_cipher=vault.seal("x"),
                expires_at=now() + timedelta(minutes=1),
            )
        )
    async with sessions.begin() as s:
        with pytest.raises(GoogleProblem, match="invalid_state"):
            await google.consume_state(s, "foreign")


def calendars():
    return [
        {"id": "one@test", "primary": True, "summary": "primary", "accessRole": "owner"},
        {"id": "shared", "summary": "shared", "accessRole": "reader"},
    ]


def token(refresh="refresh"):
    result = {"access_token": "access", "expires_in": 3600, "scope": " ".join(SCOPES)}
    if refresh:
        result["refresh_token"] = refresh
    return result


async def test_calendar_sync_preserves_preferences_and_updates_rights(db):
    sessions, google, vault, settings = db
    async with sessions.begin() as s:
        await google.save_tokens(s, token(), calendars())
        rows = (await s.scalars(select(Calendar).order_by(Calendar.id))).all()
        assert all(c.section == "unconfigured" and not c.busy for c in rows)
        rows[0].section, rows[0].busy, rows[0].purpose = "mine", True, "work"
        rows[0].notify_changes = True
    changed = [dict(calendars()[0], accessRole="reader")]
    async with sessions.begin() as s:
        conn = await google.connection(s)
        await google.save_calendars(s, conn, changed)
    async with sessions() as s:
        rows = (await s.scalars(select(Calendar).order_by(Calendar.id))).all()
        assert (rows[0].section, rows[0].busy, rows[0].purpose, rows[0].notify_changes) == (
            "mine",
            True,
            "work",
            True,
        )
        assert rows[0].access_role == "reader"
        assert not rows[1].available


async def test_missing_refresh_does_not_erase_or_cross_accounts(db):
    sessions, google, vault, settings = db
    async with sessions.begin() as s:
        await google.save_tokens(s, token(), calendars())
    async with sessions.begin() as s:
        await google.save_tokens(s, token(None), calendars())
        assert vault.open((await google.connection(s)).refresh_cipher) == "refresh"
    async with sessions.begin() as s:
        with pytest.raises(GoogleProblem, match="missing_refresh_token"):
            await google.save_tokens(s, token(None), [dict(calendars()[0], id="other@test")])


@respx.mock
async def test_pagination_and_refresh_after_restart(db):
    sessions, google, vault, settings = db
    async with sessions.begin() as s:
        await google.save_tokens(s, token(), calendars())
        conn = await google.connection(s)
        conn.expires_at = now() - timedelta(seconds=1)
    refresh = respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200, json={"access_token": "renewed", "token_type": "Bearer", "expires_in": 3600}
        )
    )
    pages = respx.get(CALENDAR_URL).mock(
        side_effect=[
            httpx.Response(200, json={"items": calendars()[:1], "nextPageToken": "page2"}),
            httpx.Response(200, json={"items": calendars()[1:]}),
        ]
    )
    async with sessions.begin() as s:
        await google.sync(s)
    assert refresh.call_count == 1 and pages.call_count == 2
    assert pages.calls[1].request.url.params["pageToken"] == "page2"
    async with sessions() as s:
        conn = await s.get(GoogleConnection, 1234)
        assert vault.open(conn.refresh_cipher) == "refresh"
        assert vault.open(conn.access_cipher) == "renewed"
        assert conn.status == "connected"


@respx.mock
async def test_revoked_refresh_and_api_denial_are_not_empty_calendars(db):
    sessions, google, vault, settings = db
    async with sessions.begin() as s:
        await google.save_tokens(s, token(), calendars())
        (await google.connection(s)).expires_at = now() - timedelta(seconds=1)
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    async with sessions.begin() as s:
        with pytest.raises(GoogleProblem, match="reauthorize"):
            await google.sync(s)
    async with sessions() as s:
        assert (await s.get(GoogleConnection, 1234)).status == "reauthorize"
        assert len((await s.scalars(select(Calendar))).all()) == 2


async def test_menu_calendar_controls_and_description_survive_new_handler(db):
    sessions, google, vault, settings = db
    async with sessions.begin() as s:
        await google.save_tokens(s, token(), calendars())
        cal = await s.scalar(select(Calendar).where(Calendar.google_id == "shared"))
        cal_id = cal.id
    transport = bot()
    ui = TelegramUI(settings, sessions, google, vault, transport)
    await ui.handle(incoming(uid=10))
    markup = transport.send_message.call_args.kwargs["reply_markup"]
    assert {row[0].callback_data for row in markup.inline_keyboard} == {
        "google",
        "calendars",
        "tasks",
        "times",
        "timezone",
        "status",
    }
    await ui.handle(incoming(uid=11, callback=f"section:{cal_id}:olya"))
    async with sessions() as s:
        cal = await s.get(Calendar, cal_id)
        assert cal.section == "olya" and not cal.busy
    await ui.handle(incoming(uid=12, callback=f"busy:{cal_id}:1"))
    await ui.handle(incoming(uid=13, callback=f"notify:{cal_id}:1"))
    await ui.handle(incoming(uid=14, callback=f"purpose:{cal_id}"))
    restarted = TelegramUI(settings, sessions, google, vault, bot())
    await restarted.handle(incoming(uid=15, text="семейные визиты"))
    async with sessions() as s:
        cal = await s.get(Calendar, cal_id)
        assert (cal.section, cal.busy, cal.notify_changes, cal.purpose) == (
            "olya",
            True,
            True,
            "семейные визиты",
        )
        assert (await s.get(Owner, 1234)).edit_calendar_id is None
    await restarted.handle(incoming(uid=16, callback="status"))
    status = restarted.bot.edit_message_text.call_args.kwargs["text"]
    assert "google: подключён" in status
    assert "утреннее расписание: 07:00, нет" in status
    settings.schedule_enabled = settings.calendar_sync_enabled = True
    await restarted.handle(incoming(uid=17, callback="status"))
    status = restarted.bot.edit_message_text.call_args.kwargs["text"]
    assert "утреннее расписание: 07:00, да" in status
    assert "синхронизация: да" in status and "сводка готовится" in status
    assert "сводки, уведомления и напоминания: выключены" not in status


@respx.mock
async def test_google_403_keeps_cached_calendars_but_shows_error(db):
    sessions, google, vault, settings = db
    async with sessions.begin() as s:
        await google.save_tokens(s, token(), calendars())
    respx.get(CALENDAR_URL).mock(return_value=httpx.Response(403, json={"error": {"code": 403}}))
    transport = bot()
    ui = TelegramUI(settings, sessions, google, vault, transport)
    await ui.handle(incoming(callback="calendars"))
    assert "отказал в доступе" in transport.edit_message_text.call_args.kwargs["text"]
    async with sessions() as s:
        assert (await s.get(GoogleConnection, 1234)).status == "api_error"
        assert len((await s.scalars(select(Calendar).where(Calendar.available))).all()) == 2


@respx.mock
async def test_401_refreshes_once_then_requires_reauthorization(db):
    sessions, google, vault, settings = db
    async with sessions.begin() as s:
        await google.save_tokens(s, token(), calendars())
    pages = respx.get(CALENDAR_URL).mock(return_value=httpx.Response(401, json={}))
    refreshed = respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200, json={"access_token": "new", "token_type": "Bearer", "expires_in": 3600}
        )
    )
    async with sessions.begin() as s:
        with pytest.raises(GoogleProblem, match="unauthorized"):
            await google.sync(s)
    assert refreshed.call_count == 1 and pages.call_count == 2
    async with sessions() as s:
        assert (await s.get(GoogleConnection, 1234)).status == "reauthorize"


async def test_http_oauth_denial_consumes_state_before_exchange(db):
    from app.main import create_app

    sessions, google, vault, settings = db
    app = create_app(settings, bot_override=bot())
    app.state.google.exchange_code = AsyncMock()
    async with sessions.begin() as s:
        url = await google.authorization_url(s)
    state = parse_qs(urlsplit(url).query)["state"][0]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        denied = await client.get(
            "/oauth/google/callback", params={"state": state, "error": "access_denied"}
        )
        assert denied.status_code == 400 and "отменено" in denied.text
        reused = await client.get(
            "/oauth/google/callback", params={"state": state, "code": "never-exchange"}
        )
        assert reused.status_code == 400 and "недействительна" in reused.text
        assert reused.headers["cache-control"] == "no-store"
    app.state.google.exchange_code.assert_not_awaited()


async def test_http_webhook_private_owner_only(db):
    from app.main import create_app

    sessions, google, vault, settings = db
    transport = bot()
    app = create_app(settings, bot_override=transport)
    headers = {"X-Telegram-Bot-Api-Secret-Token": settings.webhook_secret.get_secret_value()}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        for update in [
            incoming(owner=999),
            incoming(chat=-1234, chat_type="group"),
            incoming(owner=999, callback="google"),
        ]:
            response = await client.post(
                "/telegram/webhook", json=update.model_dump(mode="json"), headers=headers
            )
            assert response.status_code == 200
        transport.send_message.assert_not_awaited()
        response = await client.post(
            "/telegram/webhook", json=incoming(uid=5).model_dump(mode="json"), headers=headers
        )
        assert response.status_code == 200
        assert transport.send_message.await_count == 1
