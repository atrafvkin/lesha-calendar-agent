"""Revision-fenced speech checkpoint and routing into the existing request pipeline."""

import asyncio

from app.db import DraftRevision, Owner, WriteOperation
from app.event_queue import enqueue
from app.event_rules import simple_answer, unsupported_source
from app.image_dates import clear_visual_answer
from app.voice import MAX_CALLS, VoiceProblem, spoken_time, temporary_audio, validate_transcript


class VoicePipeline:
    def __init__(self, pipeline, service):
        self.pipeline, self.service = pipeline, service

    async def transcribe(self, job, req, p):
        pipe = self.pipeline
        item = p["voices"][-1]
        if item["status"] == "ready":
            return False
        if not pipe.settings.openai_api_key:
            await pipe.transition(job, "error", error="voice_unavailable", retryable=False)
            return False
        if (
            not pipe.settings.voice_enabled
            or pipe.settings.event_write_mode != p["write_mode"]
            or p["write_mode"] == "off"
        ):
            await pipe.transition(job, "error", error="voice_disabled", retryable=False)
            return False
        async with pipe.sessions() as s:
            if await s.get(WriteOperation, req.id) and p.get("edit_mode") != "created":
                return False
        if item["calls"] >= MAX_CALLS or item["download_attempts"] >= 3:
            await pipe.transition(job, "error", error="voice_attempt_limit", retryable=False)
            return False

        async def downloading(s, row, data):
            data["voices"][-1]["download_attempts"] += 1

        if not await pipe.mutate(job, downloading):
            return False
        try:
            async with asyncio.timeout(80):
                with temporary_audio() as path:
                    info = await self.service.download(item, path)

                    async def calling(s, row, data):
                        current = data["voices"][-1]
                        current["calls"] += 1
                        current["audio"] = info

                    # Fence cancellation/revision after download and before paying for speech.
                    if not await pipe.mutate(job, calling):
                        return False
                    text, meta = await self.service.transcribe(path, info)
                    failure = None
                    try:
                        text = validate_transcript(text)
                    except VoiceProblem as exc:
                        failure = exc.kind

                    async def save(s, row, data):
                        current = data["voices"][-1]
                        current["result"] = meta
                        current["status"] = "invalid" if failure else "ready"
                        if failure:
                            data.update(error=failure, retryable=False)
                            row.status = "error"
                        else:
                            current["transcript"] = text
                            row.status = "voice_ready"
                            await enqueue(s, row)
                        row.card_version += 1
                        await enqueue(s, row, "card")

                    await pipe.mutate(job, save)
            return False
        except (VoiceProblem, TimeoutError) as exc:
            code = getattr(exc, "kind", "voice_unavailable")
            retry = getattr(exc, "retryable", True)
            current_req, current = await pipe.snapshot(job)
            if current_req is None:
                return False
            item = current["voices"][-1]
            can_retry = retry and item["calls"] < MAX_CALLS and item["download_attempts"] < 3
            if can_retry and job.attempts < 2:
                return True
            await pipe.transition(job, "error", error=code, retryable=can_retry, voice_error=True)
            return False

    async def apply(self, job, req, p):
        async def action(s, row, data):
            item = data["voices"][-1]
            if item["status"] != "ready":
                raise VoiceProblem("voice_invalid")
            text = item["transcript"]
            data.pop("transcript_page", None)
            data.pop("voice_error", None)
            if item["role"] == "new":
                data["text"] = text
                row.status = "unsupported" if unsupported_source(text) else "parsing"
            elif (
                item["field"] in ("edit", "created_edit") and self.pipeline.settings.pending_enabled
            ):
                data["patch_text"] = text
                data["patch_context"] = {
                    k: item[k]
                    for k in ("received_at", "reference_at", "origin_kind", "source_kind")
                }
                row.status, row.awaiting_field = "patching", None
            else:
                answer = simple_answer(
                    data["parsed"],
                    item["field"],
                    spoken_time(text) if item["field"] == "time" else text,
                    item["reference_at"],
                    data["timezone_snapshot"],
                    data["received_at"],
                )
                if item["field"] == "calendar":
                    from app.calendar_choice import calendar_answer

                    answer = calendar_answer(
                        data["parsed"],
                        text,
                        data.get("calendars", []),
                        self.pipeline.settings.profile,
                        (await s.get(Owner, row.owner_id)).default_calendar_id,
                    )
                if answer:
                    if item["field"] != "date" or answer.get("date"):
                        clear_visual_answer(data, item["field"])
                    data["parsed"], row.status, row.awaiting_field = answer, "checking", None
                    s.add(
                        DraftRevision(
                            request_id=row.id,
                            revision=row.revision,
                            payload_cipher=self.pipeline.vault.seal_json(
                                {"parsed": answer, "source": "voice_deterministic"}
                            ),
                        )
                    )
                elif data.get("edit_mode") == "created":
                    data["patch_text"] = text
                    data["patch_context"] = {
                        k: item[k]
                        for k in ("received_at", "reference_at", "origin_kind", "source_kind")
                    }
                    row.status, row.awaiting_field = "patching", None
                elif row.parse_calls < 3:
                    data["clarification"] = text
                    data["clarification_field"] = item["field"]
                    data["clarification_context"] = {
                        k: item[k]
                        for k in ("received_at", "reference_at", "origin_kind", "source_kind")
                    }
                    row.status, row.awaiting_field = "parsing", None
                else:
                    row.status, row.awaiting_field = "awaiting", item["field"]
                    # Keep the concrete question and the saved draft.
            if data.get("edit_mode") == "created" and row.status == "checking":
                data["patch_fields"] = list(set(data.get("patch_fields", [])) | {item["field"]})
                row.status = "edit_checking"
            item["status"] = "applied"
            row.card_version += 1
            await enqueue(s, row, "card")

        await self.pipeline.mutate(job, action)
        return True  # Existing work resumes only after this routing checkpoint commits.
