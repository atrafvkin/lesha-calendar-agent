"""A fenced multimodal checkpoint, then the unchanged calendar pipeline."""

import asyncio
from contextlib import ExitStack
from datetime import datetime

from app.db import DraftRevision, WriteOperation, now
from app.event_queue import enqueue
from app.google import GoogleProblem
from app.image_dates import guard_visual
from app.images import MAX_TOTAL, ImageProblem, temporary_image
from app.parser import ParseProblem


class ImagePipeline:
    def __init__(self, pipeline, service):
        self.pipeline, self.service = pipeline, service

    async def parse(self, job, req, p):
        pipe = self.pipeline
        if (
            not pipe.settings.image_enabled
            or pipe.settings.event_write_mode != p["write_mode"]
            or p["write_mode"] == "off"
        ):
            await pipe.transition(job, "error", error="image_disabled", retryable=False)
            return False
        async with pipe.sessions() as s:
            if await s.get(WriteOperation, req.id):
                return False
        wait_until = None

        async def seal(s, row, data):
            nonlocal wait_until
            batch = data["image_batches"][-1]
            if batch["status"] == "collecting":
                ready = datetime.fromisoformat(batch["ready_at"])
                if ready > now():
                    wait_until = ready
                    return
                batch["status"], row.status = "sealed", "image_parsing"
                row.card_version += 1
                await enqueue(s, row, "card")

        if not await pipe.mutate(job, seal):
            return False
        if wait_until:
            return wait_until
        req, p = await pipe.snapshot(job)
        if req is None or req.status != "image_parsing":
            return False
        batch = p["image_batches"][-1]
        if batch["calls"] >= 2 or batch["download_attempts"] >= 3:
            await pipe.transition(job, "error", error="image_attempt_limit", retryable=False)
            return False
        try:
            async with asyncio.timeout(80):
                account, calendars = await pipe.events.fresh_calendars(p.get("account"))
                writable = pipe.events.writable(calendars)
                if not writable:
                    raise GoogleProblem("no_writable_calendar")
                choices = [
                    {
                        "id": c["id"],
                        "title": c["title"][:120],
                        "purpose": c["purpose"][:300],
                        "description": c["description"][:150],
                        "automatic": c.get("section") != "view",
                    }
                    for c in writable[:50]
                ]

                async def downloading(s, row, data):
                    data["image_batches"][-1]["download_attempts"] += 1
                    data.update(account=account, calendars=choices)

                if not await pipe.mutate(job, downloading):
                    return False
                previous_bytes = sum(
                    i.get("image", {}).get("bytes", 0)
                    for b in p["image_batches"][:-1]
                    for i in b["items"]
                )
                with ExitStack() as stack:
                    files = []
                    async with asyncio.timeout(30):
                        remaining = MAX_TOTAL - previous_bytes
                        for item in batch["items"]:
                            path = stack.enter_context(temporary_image())
                            info = await self.service.download(item, path, remaining)
                            remaining -= info["bytes"]
                            if remaining < 0:
                                raise ImageProblem("image_total")
                            files.append((path, info))
                    ctx = {
                        k: p[k]
                        for k in (
                            "received_at",
                            "reference_at",
                            "timezone_snapshot",
                            "default_duration_minutes",
                        )
                    }
                    ctx.update(
                        text="извлеки одну встречу из приложенных изображений и подписей",
                        source_kind="image",
                        origin_kind=p.get("origin_kind"),
                        calendars=choices,
                        previous_draft=p.get("parsed"),
                    )
                    sources = [
                        {
                            k: item[k]
                            for k in ("caption", "received_at", "reference_at", "origin_kind")
                        }
                        for item in batch["items"]
                    ]

                    async def calling(s, row, data):
                        current = data["image_batches"][-1]
                        if not current.get("counted"):
                            if row.parse_calls >= 3:
                                raise ParseProblem("parse_limit")
                            row.parse_calls += 1
                            current["counted"] = True
                        current["calls"] += 1
                        for item, (_, info) in zip(current["items"], files, strict=True):
                            item["image"] = info

                    if not await pipe.mutate(job, calling):
                        return False
                    raw, meta = await pipe.parser.parse_images(ctx, sources, files)
                    parsed, provenance = guard_visual(
                        raw,
                        sources,
                        p["timezone_snapshot"],
                        p.get("parsed"),
                        p.get("visual_dates", {}).get("unresolved_dates", []),
                        p["received_at"],
                    )
                    if p["write_mode"] == "test" and not parsed["summary"].startswith("[тест]"):
                        parsed["summary"] = "[тест] " + parsed["summary"][:293]

                    async def save(s, row, data):
                        if row.status != "image_parsing":
                            return
                        current = data["image_batches"][-1]
                        current.update(status="parsed", result=meta, provenance=provenance)
                        for item in current["items"]:
                            item["status"] = "parsed"
                        data.update(
                            parsed=parsed,
                            usage=meta,
                            visual_dates=provenance,
                            parsed_source_text="\n".join(i["caption"] for i in current["items"]),
                            parsed_reference_at=None,
                            parsed_origin_kind="direct",
                        )
                        if current["role"] == "new":
                            data["text"] = data["parsed_source_text"]
                        data.pop("image_error", None)
                        data.pop("transcript_page", None)
                        s.add(
                            DraftRevision(
                                request_id=row.id,
                                revision=row.revision,
                                payload_cipher=pipe.vault.seal_json(
                                    {
                                        "parsed": parsed,
                                        "visual": provenance,
                                        "source": "image",
                                        **meta,
                                    }
                                ),
                            )
                        )
                        row.status, row.awaiting_field = "checking", None
                        row.card_version += 1
                        await enqueue(s, row, "card")
                        await enqueue(s, row)

                    await pipe.mutate(job, save)
            return False  # New work job can run only after the saved visual checkpoint.
        except (ImageProblem, ParseProblem, GoogleProblem, TimeoutError) as exc:
            code = getattr(exc, "kind", "image_unavailable")
            retryable = getattr(
                exc,
                "retryable",
                code in ("api_error", "image_unavailable", "temporary_error", "check_failed"),
            )
            current_req, current = await pipe.snapshot(job)
            if current_req is None:
                return False
            batch = current["image_batches"][-1]
            can_retry = retryable and batch["calls"] < 2 and batch["download_attempts"] < 3
            if can_retry and job.attempts < 2:
                return True
            await pipe.transition(job, "error", error=code, retryable=can_retry, image_error=True)
            return False
