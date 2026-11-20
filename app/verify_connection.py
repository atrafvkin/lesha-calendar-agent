"""Explicit operator check; never imported by application startup or public routes."""

import argparse
import asyncio
import hashlib
import json
from collections import Counter

from aiogram import Bot
from sqlalchemy import select

from app.config import Settings
from app.db import Calendar, Owner, lock_owner, make_database
from app.google import SCOPES, GoogleService
from app.security import Vault


def preferences_hash(rows):
    values = [(c.id, c.section, c.busy, c.notify_changes, c.purpose) for c in rows]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


async def verify(expected=None):
    settings = Settings()
    engine, sessions = make_database(settings.sql_url)
    google = GoogleService(settings, Vault(settings.token_encryption_key.get_secret_value()))
    try:
        async with sessions.begin() as db:
            await lock_owner(db, settings.owner_telegram_id)
            connection = await google.connection(db)
            owner = await db.get(Owner, settings.owner_telegram_id)
            rows = list(
                await db.scalars(
                    select(Calendar)
                    .where(Calendar.owner_id == settings.owner_telegram_id)
                    .order_by(Calendar.id)
                )
            )
            before = preferences_hash(rows)
            if expected and expected != before:
                raise RuntimeError("saved preferences differ")
            previous_expiry = connection.expires_at
            access = await google.access_token(db, force=True)
            calendars = await google.fetch_calendars(access)
            await google.save_calendars(db, connection, calendars)
            await db.flush()
            if preferences_hash(rows) != before:
                raise RuntimeError("sync changed saved preferences")
            result = {
                "google": connection.status,
                "timezone": owner.timezone,
                "calendars": len(calendars),
                "sections": dict(Counter(c.section for c in rows)),
                "busy": sum(c.busy for c in rows),
                "notifications": sum(c.notify_changes for c in rows),
                "roles": sorted({c["accessRole"] for c in calendars}),
                "scopes_correct": set(connection.granted_scopes.split()) == set(SCOPES),
                "refresh_saved": bool(connection.refresh_cipher),
                "expiry_advanced": connection.expires_at > previous_expiry,
                "preferences_unchanged": True,
                "preferences_hash": before,
                "expected_hash_matched": expected == before if expected else None,
            }
        print(json.dumps(result), flush=True)
        async with Bot(settings.bot_token.get_secret_value()) as bot:
            me, hook = await bot.get_me(), await bot.get_webhook_info()
            print(
                json.dumps(
                    {
                        "bot": me.username,
                        "webhook_correct": hook.url
                        == settings.public_base_url + "/telegram/webhook",
                        "pending": hook.pending_update_count,
                        "webhook_error": bool(hook.last_error_date),
                    }
                ),
                flush=True,
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="refresh google and check saved preferences")
    parser.add_argument("--expect-preferences")
    args = parser.parse_args()
    try:
        asyncio.run(verify(args.expect_preferences))
    except Exception as exc:
        # OAuth/transport errors may contain secrets; only expose the exception type.
        print("verification_failed:" + type(exc).__name__, flush=True)
        raise SystemExit(1) from None
