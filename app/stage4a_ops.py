"""Explicit synthetic voice acceptance only; never read secrets into operator output."""

import argparse
import asyncio
import json
from pathlib import Path

from aiogram import Bot
from aiogram.types import FSInputFile
from sqlalchemy import select

from app.config import Settings
from app.db import (
    Calendar,
    DraftRevision,
    EventJob,
    EventRequest,
    WriteOperation,
    make_database,
    now,
)
from app.google import GoogleService
from app.google_events import TEST_TITLE, GoogleEvents, confirmed_result
from app.security import Vault
from app.stage2_ops import BASELINE
from app.verify_connection import preferences_hash
from app.voice import TEMP_DIR, inspect_audio

FIXTURES = Path(__file__).parent / "voice_fixtures"


async def main(action, fixture):
    settings = Settings()
    engine, sessions = make_database(settings.sql_url)
    vault = Vault(settings.token_encryption_key.get_secret_value())
    try:
        async with sessions() as s:
            rows = list(
                await s.scalars(
                    select(Calendar)
                    .where(Calendar.owner_id == settings.owner_telegram_id)
                    .order_by(Calendar.id)
                )
            )
            test = next((c for c in rows if c.id == settings.test_calendar_id), None)
            legacy = [c for c in rows if c.id != settings.test_calendar_id]
            if (
                not test
                or test.title.strip().casefold() != TEST_TITLE
                or len(legacy) != 6
                or preferences_hash(legacy) != BASELINE
            ):
                raise RuntimeError("baseline_mismatch")
        if action == "send":
            if (
                settings.event_write_mode != "test"
                or not settings.voice_enabled
                or not settings.bot_token
            ):
                raise RuntimeError("test_voice_mode_required")
            manifest = json.loads((FIXTURES / "manifest.json").read_text())
            if fixture not in manifest:
                raise RuntimeError("unknown_synthetic_fixture")
            key = "stage4a:fixture:" + fixture
            async with sessions() as s:
                saved = await s.get(EventJob, key)
                if saved:
                    print(
                        json.dumps(
                            {
                                "fixture": fixture,
                                "already_sent": True,
                                **vault.open_json(saved.payload_cipher),
                            }
                        ),
                        flush=True,
                    )
                    return
            path = FIXTURES / (fixture + ".m4a")
            audio = inspect_audio(path)
            bot = Bot(settings.bot_token.get_secret_value())
            try:
                msg = await bot.send_voice(
                    chat_id=settings.owner_telegram_id,
                    voice=FSInputFile(path),
                    duration=round(audio["duration_seconds"]),
                )
                if not msg.voice:
                    raise RuntimeError("telegram_did_not_return_voice")
            finally:
                await bot.session.close()
            proof = {
                "message_id": msg.message_id,
                "duration": msg.voice.duration,
                "bytes": msg.voice.file_size,
                "type": "voice",
            }
            async with sessions.begin() as s:
                s.add(
                    EventJob(
                        id=key,
                        kind="fixture",
                        revision=1,
                        status="done",
                        attempts=1,
                        run_at=now(),
                        payload_cipher=vault.seal_json(proof),
                    )
                )
            print(json.dumps({"fixture": fixture, **proof}), flush=True)
            return
        async with sessions() as s:
            requests = list(await s.scalars(select(EventRequest).order_by(EventRequest.created_at)))
            revisions = list(await s.scalars(select(DraftRevision)))
            operations = {o.request_id: o for o in await s.scalars(select(WriteOperation))}
            active = sum(
                r.status not in ("succeeded", "cancelled", "unsupported") for r in requests
            )
        events = GoogleEvents(settings, sessions, GoogleService(settings, vault), vault)
        calls, submitted_seconds, input_tokens, output_tokens, total_tokens, count = (
            0,
            0.0,
            0,
            0,
            0,
            0,
        )
        for req in requests:
            p = vault.open_json(req.payload_cipher)
            if not p.get("voices") or p.get("write_mode") != "test":
                continue
            count += 1
            items = []
            for item in p["voices"]:
                calls += item["calls"]
                seconds = item.get("audio", {}).get("duration_seconds", 0)
                submitted_seconds += item["calls"] * seconds
                items.append(
                    {
                        "origin": item["origin_kind"],
                        "calls": item["calls"],
                        "duration_seconds": seconds,
                        "format": item.get("audio", {}).get("extension"),
                        "transcript_chars": len(item.get("transcript", "")),
                        "model": item.get("result", {}).get("model"),
                        "api_usage": item.get("result", {}).get("usage"),
                    }
                )
            for rev in revisions:
                if rev.request_id == req.id:
                    usage = vault.open_json(rev.payload_cipher).get("usage", {})
                    input_tokens += usage.get("input_tokens", 0)
                    output_tokens += usage.get("output_tokens", 0)
                    total_tokens += usage.get("total_tokens", 0)
            op = operations.get(req.id)
            confirmed = False
            if action == "audit" and op and op.status == "succeeded":
                data = vault.open_json(op.payload_cipher)
                if data["google_id"] != test.google_id or not data["body"]["summary"].startswith(
                    "[тест]"
                ):
                    raise RuntimeError("not_marked_test")
                result = await events.get(data)
                confirmed_result(result, data, req.id)
                confirmed = True
            draft = p.get("resolved", {})
            print(
                json.dumps(
                    {
                        "id": req.id[:8],
                        "status": req.status,
                        "revision": req.revision,
                        "card_id": req.card_message_id,
                        "parser_calls": req.parse_calls,
                        "source_kind": p["source_kind"],
                        "origin": p.get("origin_kind"),
                        "reference_at": p["reference_at"],
                        "received_at": p["received_at"],
                        "voices": items,
                        "google_confirmed": confirmed,
                        "operation": op.status if op else None,
                        "start": draft.get("start"),
                        "recurrence": draft.get("recurrence"),
                    }
                ),
                flush=True,
            )
        print(
            json.dumps(
                {
                    "mode": settings.event_write_mode,
                    "voice_enabled": settings.voice_enabled,
                    "recurring_enabled": settings.recurring_enabled,
                    "speech_model": settings.openai_transcription_model,
                    "parser_model": settings.openai_model,
                    "test_requests": count,
                    "active_requests": active,
                    "speech_calls_started": calls,
                    "audio_seconds_submitted": round(submitted_seconds, 3),
                    "estimated_speech_usd_at_2026_11_20_rate": round(
                        submitted_seconds / 60 * 0.0045, 6
                    ),
                    "parser_input_tokens": input_tokens,
                    "parser_output_tokens": output_tokens,
                    "parser_total_tokens": total_tokens,
                    "baseline_six_unchanged": True,
                    "test_busy": test.busy,
                    "notifications": sum(c.notify_changes for c in rows),
                    "temporary_audio_files": len(list(TEMP_DIR.glob("voice-*.audio"))),
                }
            ),
            flush=True,
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["status", "audit", "send"], nargs="?", default="status")
    parser.add_argument("fixture", nargs="?")
    args = parser.parse_args()
    try:
        asyncio.run(main(args.action, args.fixture))
    except Exception as exc:
        print("voice_operator_failed:" + type(exc).__name__, flush=True)
        raise SystemExit(1) from None
