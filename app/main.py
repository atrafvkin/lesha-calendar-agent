import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from html import escape
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import BotCommand, Update
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import ValidationError
from sqlalchemy import select, text

from app.calendar_sync import wake_sync
from app.config import Settings
from app.db import EventRequest, ensure_owner, lock_owner, make_database, now
from app.event_flow import EventFlow
from app.event_pipeline import EventPipeline
from app.event_queue import Worker, enqueue
from app.google import GoogleProblem, GoogleService
from app.google_events import GoogleEvents
from app.google_tasks import save_access
from app.images import clean_orphan_images
from app.parser import EventParser
from app.pdfs import clean_orphan_pdfs
from app.schedule import wake_schedule
from app.security import Vault, valid_secret
from app.telegram_ui import TEXT, TelegramUI
from app.voice import clean_orphan_audio

logger = logging.getLogger("lesha")

# Search Console issued this public ownership file for the OAuth home page only.
OAUTH_HOME_HOST = "lesha-calendar-agent-production.up.railway.app"
GOOGLE_OWNERSHIP_FILE = "googled81332e4a244aca0.html"


async def configure_telegram(bot, settings):
    # Cosmetic Telegram changes have much stricter limits than webhook registration.
    # A restart must not spend those limits or make availability depend on them.
    if (await bot.get_me()).username.casefold() != settings.telegram_username.casefold():
        raise RuntimeError("bot identity differs from configured instance")
    try:
        if (await bot.get_my_name()).name != settings.bot_name:
            await bot.set_my_name(name=settings.bot_name)
        if settings.bot_description:
            description = await bot.get_my_description()
            if description.description != settings.bot_description:
                await bot.set_my_description(description=settings.bot_description)
    except TelegramRetryAfter:
        logger.warning("telegram name update deferred by rate limit")
    commands = [
        BotCommand(command="start", description=TEXT["command_start"]),
        BotCommand(command="menu", description=TEXT["labels"]["menu"]),
    ]
    try:
        if await bot.get_my_commands() != commands:
            await bot.set_my_commands(commands)
    except TelegramRetryAfter:
        logger.warning("telegram commands update deferred by rate limit")
    expected_url = settings.public_base_url + "/telegram/webhook"
    await bot.set_webhook(
        expected_url,
        secret_token=settings.webhook_secret.get_secret_value(),
        allowed_updates=["message", "callback_query"],
        drop_pending_updates=False,
        max_connections=1,
    )
    if (await bot.get_webhook_info()).url != expected_url:
        raise RuntimeError("telegram did not confirm the webhook for this instance")


def create_app(settings=None, bot_override=None):
    settings = settings or Settings()
    engine, sessions = make_database(settings.sql_url)
    vault = Vault(settings.token_encryption_key.get_secret_value())
    google = GoogleService(settings, vault)
    bot = bot_override or (
        Bot(settings.bot_token.get_secret_value()) if settings.bot_token else None
    )
    ui = TelegramUI(settings, sessions, google, vault, bot)
    flow = EventFlow(settings, sessions, vault)
    events = GoogleEvents(settings, sessions, google, vault)
    pipeline = EventPipeline(settings, sessions, vault, bot, EventParser(settings), events)
    worker = Worker(sessions, pipeline)

    @asynccontextmanager
    async def lifespan(app):
        clean_orphan_audio()
        clean_orphan_pdfs()
        clean_orphan_images(max_age=0)  # Local files from a dead process; no workers yet.
        # Seed only missing owner. A deploy never resets saved preferences.
        async with sessions.begin() as session:
            from app.calendar_choice import ensure_default_calendar
            from app.db import Owner

            if await session.scalar(
                select(Owner.id).where(Owner.id != settings.owner_telegram_id).limit(1)
            ):
                raise RuntimeError("database belongs to a different owner")
            owner = await ensure_owner(session, settings.owner_telegram_id)
            await ensure_default_calendar(session, owner, settings.profile)
            await wake_schedule(session, settings)
            await wake_sync(session, settings)
            if settings.schedule_enabled:
                # Adopt only exact IDs already recorded by the request outbox, never ranges.
                for row in await session.scalars(
                    select(EventRequest).where(
                        EventRequest.status.in_(("succeeded", "cancelled")),
                        EventRequest.updated_at > now() - timedelta(hours=48),
                    )
                ):
                    if (
                        vault.open_json(row.payload_cipher)
                        .get("dialog", {})
                        .get("final_message_id")
                    ):
                        await enqueue(session, row, "cleanup")
        if bot and not bot_override:
            try:
                await configure_telegram(bot, settings)
            except Exception as exc:
                await bot.session.close()
                await engine.dispose()
                logger.error("telegram setup failed: %s", type(exc).__name__)
                raise RuntimeError("telegram setup failed") from None
            logger.info("telegram webhook configured")
        else:
            logger.info("http foundation started; telegram configuration pending")
        tasks = [asyncio.create_task(worker.run()) for _ in range(2)] if bot else []
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task
        if bot and not bot_override:
            await bot.session.close()
        await engine.dispose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    from app.url_probe import install as install_url_probe

    install_url_probe(app, settings)
    app.state.sessions, app.state.google, app.state.ui = sessions, google, ui
    app.state.flow, app.state.worker = flow, worker

    def public_page(name):
        return HTMLResponse(
            (Path(__file__).parent / "pages" / name)
            .read_text(encoding="utf-8")
            .replace("{{bot_name}}", escape(settings.bot_name.lower()))
            .replace("{{username}}", settings.telegram_username),
            headers={
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/")
    async def home():
        return public_page("index.html")

    @app.get("/privacy")
    async def privacy():
        return public_page("privacy.html")

    if settings.public_base_url == f"https://{OAUTH_HOME_HOST}":

        @app.get(f"/{GOOGLE_OWNERSHIP_FILE}")
        async def google_site_verification(request: Request):
            if request.url.hostname != OAUTH_HOME_HOST:
                raise HTTPException(status_code=404)
            return HTMLResponse(f"google-site-verification: {GOOGLE_OWNERSHIP_FILE}")

    @app.middleware("http")
    async def safe_errors(request, call_next):
        try:
            return await call_next(request)
        except Exception as exc:
            logger.error("request failed: %s", type(exc).__name__)
            return JSONResponse({"status": "error"}, status_code=503)

    @app.get("/version")
    async def version():
        revision = Path(__file__).with_name("REVISION")
        return {"commit": revision.read_text().strip() if revision.is_file() else "development"}

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/ready")
    async def ready():
        try:
            async with asyncio.timeout(5), engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
                revision = await conn.scalar(text("SELECT version_num FROM alembic_version"))
                if not revision:
                    raise RuntimeError("migrations required")
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ready"}

    @app.post("/telegram/webhook")
    async def webhook(request: Request):
        if not valid_secret(
            request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""),
            settings.webhook_secret.get_secret_value(),
        ):
            return JSONResponse({"status": "forbidden"}, status_code=403)
        if not bot:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 1_000_000:
                return JSONResponse({"status": "too_large"}, status_code=413)
        try:
            update = Update.model_validate_json(raw)
        except ValidationError:
            return JSONResponse({"status": "invalid"}, status_code=400)
        try:
            async with asyncio.timeout(50):
                if not await flow.accept(update):
                    await ui.handle(update)
        except Exception as exc:
            logger.error("telegram update failed: %s", type(exc).__name__)
            return JSONResponse({"status": "retry"}, status_code=503)
        return {"ok": True}

    def oauth_page(key, code=200):
        return HTMLResponse(
            '<!doctype html><html lang="ru"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width">'
            f"<title>{escape(settings.bot_name.lower())}</title><p>" + TEXT[key] + "</p></html>",
            status_code=code,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
            },
        )

    @app.get("/oauth/google/callback")
    async def callback(request: Request):
        if not settings.google_configured:
            return oauth_page("oauth_failed", 503)
        state = request.query_params.get("state", "")
        try:
            async with sessions.begin() as session:
                await lock_owner(session, settings.owner_telegram_id)
                verifier = await google.consume_state(session, state)
        except GoogleProblem:
            return oauth_page("oauth_invalid", 400)
        # State consumption is committed before code exchange, including cancellation/failure.
        async with sessions.begin() as session:
            await lock_owner(session, settings.owner_telegram_id)
            conn = await google.connection(session)
            tasks = state.startswith("tasks.")
            if request.query_params.get("error"):
                if tasks:
                    return oauth_page("task_oauth_failed", 400)
                conn.status, conn.last_error = "reauthorize", "consent_denied"
                return oauth_page("oauth_denied", 400)
            code = request.query_params.get("code", "")
            if not code or len(code) > 4096:
                if tasks:
                    return oauth_page("task_oauth_failed", 400)
                conn.status, conn.last_error = "reauthorize", "missing_code"
                return oauth_page("oauth_failed", 400)
            try:
                token = await google.exchange_code(code, verifier)
                calendars = await google.fetch_calendars(token["access_token"])
                if tasks:
                    await save_access(
                        session,
                        google,
                        conn,
                        token,
                        calendars,
                        write=state.startswith("tasks.write."),
                    )
                    await wake_schedule(session, settings)
                    return oauth_page(
                        "task_write_success"
                        if state.startswith("tasks.write.")
                        else "task_oauth_success"
                    )
                await google.save_tokens(session, token, calendars)
                await wake_schedule(session, settings)
            except GoogleProblem as exc:
                if tasks:
                    return oauth_page("task_oauth_failed", 400)
                conn.status, conn.last_error = "reauthorize", exc.kind
                return oauth_page("oauth_failed", 400)
        return oauth_page("oauth_success")

    return app
