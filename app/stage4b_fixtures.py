"""Explicit synthetic test attachments to the owner; no calendar writes or secret output."""

import asyncio
import json
from pathlib import Path

from aiogram import Bot
from aiogram.types import FSInputFile, InputMediaPhoto
from sqlalchemy import select

from app.config import Settings
from app.db import Calendar, EventJob, make_database, now
from app.google_events import TEST_TITLE
from app.security import Vault
from app.stage2_ops import BASELINE
from app.verify_connection import preferences_hash

ROOT = Path(__file__).parent / "image_fixtures"


async def main():
    cfg = Settings()
    if cfg.event_write_mode != "test" or not cfg.image_enabled or not cfg.bot_token:
        raise RuntimeError("test_image_mode_required")
    engine, sessions = make_database(cfg.sql_url)
    vault = Vault(cfg.token_encryption_key.get_secret_value())
    bot = Bot(cfg.bot_token.get_secret_value())
    try:
        async with sessions() as s:
            rows = list(await s.scalars(select(Calendar).order_by(Calendar.id)))
            test = next(c for c in rows if c.id == cfg.test_calendar_id)
            legacy = [c for c in rows if c.id != test.id]
            if (
                test.title.casefold() != TEST_TITLE
                or len(legacy) != 6
                or preferences_hash(legacy) != BASELINE
            ):
                raise RuntimeError("baseline_mismatch")
        for name in ("caption", "album", "relative", "conflict", "weekly", "missing_time"):
            key = "stage4b:fixture:" + name
            async with sessions() as s:
                existing = await s.get(EventJob, key)
            if existing:
                print(
                    json.dumps(
                        {
                            "fixture": name,
                            "already_sent": True,
                            **vault.open_json(existing.payload_cipher),
                        }
                    ),
                    flush=True,
                )
                continue
            if name == "caption":
                msgs = [
                    await bot.send_document(
                        chat_id=cfg.owner_telegram_id,
                        document=FSInputFile(ROOT / "caption.png"),
                        caption="добавь это в календарь «тесты календарного агента»",
                    )
                ]
            elif name == "album":
                msgs = await bot.send_media_group(
                    chat_id=cfg.owner_telegram_id,
                    media=[
                        InputMediaPhoto(media=FSInputFile(ROOT / f"album{i}.png")) for i in (1, 2)
                    ],
                )
            else:
                msgs = [
                    await bot.send_photo(
                        chat_id=cfg.owner_telegram_id, photo=FSInputFile(ROOT / (name + ".png"))
                    )
                ]
            proof = {"message_ids": [m.message_id for m in msgs]}
            async with sessions.begin() as s:
                s.add(
                    EventJob(
                        id=key,
                        kind="fixture",
                        status="done",
                        revision=1,
                        attempts=1,
                        run_at=now(),
                        payload_cipher=vault.seal_json(proof),
                    )
                )
            print(json.dumps({"fixture": name, **proof}), flush=True)
    finally:
        await bot.session.close()
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print("image_fixtures_failed:" + type(exc).__name__, flush=True)
        raise SystemExit(1) from None
