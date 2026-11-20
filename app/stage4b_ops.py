"""Read-only image acceptance audit. No source bytes, file IDs or credentials in output."""

import argparse
import asyncio
import json
from pathlib import Path

from sqlalchemy import select

from app.config import Settings
from app.db import Calendar, EventJob, EventRequest, WriteOperation, make_database
from app.google import GoogleService
from app.google_events import TEST_TITLE, GoogleEvents, confirmed_result
from app.images import TEMP_DIR
from app.security import Vault
from app.stage2_ops import BASELINE
from app.verify_connection import preferences_hash


def estimated_usd(usage):
    # Official standard short-context rates checked 2026-11-21; estimate, not invoice.
    details = usage.get("input_tokens_details") or {}
    cached = details.get("cached_tokens", 0)
    writes = details.get("cache_write_tokens", 0)
    long_writes = (details.get("cache_write_tokens_details") or {}).get("ttl_12h_tokens", 0)
    ordinary = max(0, usage.get("input_tokens", 0) - cached - writes)
    return (
        ordinary * 0.10
        + cached * 0.01
        + (writes - long_writes) * 0.125
        + long_writes * 0.25
        + usage.get("output_tokens", 0) * 0.50
    ) / 1_000_000


async def main(action):
    settings = Settings()
    engine, sessions = make_database(settings.sql_url)
    vault = Vault(settings.token_encryption_key.get_secret_value())
    events = GoogleEvents(settings, sessions, GoogleService(settings, vault), vault)
    try:
        async with sessions() as s:
            calendars = list(await s.scalars(select(Calendar).order_by(Calendar.id)))
            test = next(
                c
                for c in calendars
                if c.id == settings.test_calendar_id and c.title.strip().casefold() == TEST_TITLE
            )
            legacy = [c for c in calendars if c.id != test.id]
            if len(legacy) != 6 or preferences_hash(legacy) != BASELINE:
                raise RuntimeError("baseline_mismatch")
            requests = list(await s.scalars(select(EventRequest).order_by(EventRequest.created_at)))
            operations = {op.request_id: op for op in await s.scalars(select(WriteOperation))}
            jobs = list(await s.scalars(select(EventJob).where(EventJob.status != "done")))
        calls, input_tokens, output_tokens, cost = 0, 0, 0, 0.0
        reports = []
        for req in requests:
            p = vault.open_json(req.payload_cipher)
            if not p.get("image_batches") or p["write_mode"] != "test":
                continue
            batches = []
            for batch in p["image_batches"]:
                meta = batch.get("result", {})
                usage = meta.get("usage", {})
                calls += batch["calls"]
                input_tokens += usage.get("input_tokens", 0)
                output_tokens += usage.get("output_tokens", 0)
                cost += estimated_usd(usage)
                batches.append(
                    {
                        "role": batch["role"],
                        "status": batch["status"],
                        "images": len(batch["items"]),
                        "calls": batch["calls"],
                        "origins": [i["origin_kind"] for i in batch["items"]],
                        "model": meta.get("model"),
                        "usage": usage,
                        "unresolved_dates": batch.get("provenance", {}).get("unresolved_dates"),
                    }
                )
            op = operations.get(req.id)
            confirmed = False
            if action == "audit" and op and op.status == "succeeded":
                data = vault.open_json(op.payload_cipher)
                if data["google_id"] != test.google_id or not data["body"]["summary"].startswith(
                    "[тест]"
                ):
                    raise RuntimeError("not_marked_test")
                confirmed_result(await events.get(data), data, req.id)
                confirmed = True
            report = {
                "id": req.id[:8],
                "status": req.status,
                "revision": req.revision,
                "awaiting_field": req.awaiting_field,
                "reason": p.get("reason"),
                "card_id": req.card_message_id,
                "parser_calls": req.parse_calls,
                "batches": batches,
                "operation": op.status if op else None,
                "google_confirmed": confirmed,
                "start": p.get("resolved", {}).get("start"),
                "recurrence": p.get("resolved", {}).get("recurrence"),
            }
            reports.append(report)
            print(json.dumps(report), flush=True)
        summary = {
            "mode": settings.event_write_mode,
            "image_enabled": settings.image_enabled,
            "voice_enabled": settings.voice_enabled,
            "recurring_enabled": settings.recurring_enabled,
            "model": settings.openai_model,
            "image_calls_started": calls,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "estimated_usd": round(cost, 8),
            "image_requests": len(reports),
            "active_requests": sum(
                r.status not in ("succeeded", "cancelled", "unsupported") for r in requests
            ),
            "pending_jobs": len(jobs),
            "baseline_six_unchanged": True,
            "test_section": test.section,
            "test_busy": test.busy,
            "test_notify": test.notify_changes,
            "notifications": sum(c.notify_changes for c in calendars),
            "temporary_image_files": len(list(TEMP_DIR.glob("image-*.bin"))),
        }
        print(json.dumps(summary), flush=True)
        Path("/tmp/stage4b-audit.json").write_text(
            json.dumps({"requests": reports, "summary": summary}, indent=2)
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["status", "audit"], nargs="?", default="status")
    try:
        asyncio.run(main(parser.parse_args().action))
    except Exception as exc:
        print("image_operator_failed:" + type(exc).__name__, flush=True)
        raise SystemExit(1) from None
