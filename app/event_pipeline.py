"""Durable worker stages. Every external result is fenced by request revision and lease."""

from datetime import datetime
from uuid import uuid4

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions

from app.db import DraftRevision, EventJob, EventRequest, WriteOperation, lock_owner, now
from app.event_cards import card
from app.event_flow import TERMINAL
from app.event_images import ImagePipeline
from app.event_queue import enqueue
from app.event_rules import NeedsField, recurrence_hint, resolve_draft
from app.event_voice import VoicePipeline
from app.google import GoogleProblem
from app.google_events import confirmed_result, event_body
from app.image_dates import guard_text_clarification
from app.images import ImageService
from app.parser import ParseProblem
from app.telegram_ui import TEXT
from app.voice import VoiceService


class EventPipeline:
    def __init__(self, settings, sessions, vault, bot, parser, events, voice=None, images=None):
        self.settings, self.sessions, self.vault = settings, sessions, vault
        self.bot, self.parser, self.events = bot, parser, events
        self.voice = VoicePipeline(self, voice or VoiceService(settings, bot))
        self.images = ImagePipeline(self, images or ImageService(bot))

    async def exhausted(self, job):
        async with self.sessions() as s:
            operation = await s.get(WriteOperation, job.request_id)
        await self.transition(
            job, "uncertain" if operation else "error", error="generic", retryable=False
        )

    async def mutate(self, job, action, allow_revision=False):
        async with self.sessions.begin() as s:
            await lock_owner(s, self.settings.owner_telegram_id)
            req = await s.get(EventRequest, job.request_id)
            lease = await s.get(EventJob, job.id)
            if (
                not req
                or lease.lease_token != job.lease_token
                or lease.lease_until <= now()
                or (not allow_revision and req.revision != job.revision)
            ):
                return False
            p = self.vault.open_json(req.payload_cipher)
            await action(s, req, p)
            req.payload_cipher = self.vault.seal_json(p)
            req.updated_at = now()
            return True

    async def transition(self, job, status, **fields):
        async def action(s, req, p):
            if req.status in TERMINAL:
                return
            req.status = status
            p.pop("transcript_page", None)
            req.awaiting_field = fields.pop("awaiting_field", None)
            p.update(fields)
            req.card_version += 1
            await enqueue(s, req, "card")

        return await self.mutate(job, action)

    async def snapshot(self, job):
        async with self.sessions() as s:
            req = await s.get(EventRequest, job.request_id)
            if not req or req.revision != job.revision or req.status in TERMINAL:
                return None, None
            return req, self.vault.open_json(req.payload_cipher)

    async def __call__(self, job):
        if job.kind == "card":
            return await self.deliver_card(job)
        if job.kind == "notice":
            p = self.vault.open_json(job.payload_cipher)
            if p.get("callback_id"):
                try:
                    await self.bot.answer_callback_query(
                        p["callback_id"], text=TEXT["events"][p["template"]][:180]
                    )
                except TelegramBadRequest:
                    pass
            else:
                await self.bot.send_message(
                    chat_id=p["owner_id"], text=TEXT["events"][p["template"]]
                )
            return False
        req, p = await self.snapshot(job)
        if req is None:
            return False
        if job.kind == "image":
            return (
                await self.images.parse(job, req, p)
                if req.status in ("image_collecting", "image_parsing")
                else False
            )
        if job.kind == "voice":
            return (
                await self.voice.transcribe(job, req, p) if req.status == "transcribing" else False
            )
        if req.status == "voice_ready":
            return await self.voice.apply(job, req, p)
        try:
            if req.status == "parsing":
                return await self.parse(job, req, p)
            if req.status in ("checking", "writing", "uncertain"):
                return await self.check_write(job, req, p)
            return False
        except (ParseProblem, GoogleProblem, NeedsField, ValueError, KeyError) as exc:
            async with self.sessions() as s:
                operation = await s.get(WriteOperation, req.id)
            code = getattr(exc, "kind", "check_failed")
            if operation and operation.status != "rejected":
                await self.transition(job, "uncertain", error=code, retryable=False)
                return job.attempts < 5
            if job.attempts < 2 and code in ("api_error", "temporary_error", "check_failed"):
                return True
            await self.transition(job, "error", error=code, retryable=req.parse_calls < 3)
            return False

    async def parse(self, job, req, p):
        account, calendars = await self.events.fresh_calendars(p.get("account"))
        writable = self.events.writable(calendars)
        if not writable:
            raise GoogleProblem("no_writable_calendar")
        choices = [
            {
                "id": c["id"],
                "title": c["title"][:120],
                "purpose": c["purpose"][:300],
                "description": c["description"][:150],
            }
            for c in writable[:50]
        ]

        async def mark(s, row, data):
            if data.get("counted_revision") != row.revision:
                if row.parse_calls >= 3:
                    raise ParseProblem("parse_limit")
                row.parse_calls += 1
                data["counted_revision"] = row.revision
            data.update(account=account, calendars=choices)

        if not await self.mutate(job, mark):
            return False
        ctx = {
            k: p[k]
            for k in (
                "received_at",
                "reference_at",
                "timezone_snapshot",
                "source_kind",
                "default_duration_minutes",
            )
        }
        ctx.update(
            text=p.get("clarification", p["text"]),
            calendars=choices,
            previous_draft=p.get("parsed"),
            origin_kind=p.get("origin_kind"),
        )
        ctx.update(p.get("clarification_context", {}))
        parsed, meta = await self.parser.parse(ctx)
        if p.get("clarification") and parsed["intent"] in ("unsupported", "multiple"):
            await self.transition(
                job, "awaiting", awaiting_field=p.get("clarification_field", "date")
            )
            return False
        previous = p.get("parsed") or {}
        if p.get("clarification") and (
            previous.get("partial_date")
            or not previous.get("date")
            or previous.get("date_precision") == "yearless"
        ):
            from app.image_dates import full_year, relative_offset

            if not full_year(ctx["text"]) and relative_offset(ctx["text"]) is None:
                parsed.update(
                    date=None, date_precision="yearless", partial_date=previous["partial_date"]
                )
        unresolved_visual = guard_text_clarification(parsed, p, ctx)
        if parsed["intent"] == "single" and recurrence_hint(p["text"]):
            parsed["intent"] = "unsupported"
        if p["write_mode"] == "test" and not parsed["summary"].startswith("[тест]"):
            parsed["summary"] = "[тест] " + parsed["summary"][:293]

        async def save(s, row, data):
            if row.status != "parsing":
                return
            data.update(parsed=parsed, usage=meta, parsed_source_text=ctx["text"])
            if data.get("visual_dates"):
                data["visual_dates"]["unresolved_dates"] = unresolved_visual
            data.pop("transcript_page", None)
            data.update(
                parsed_reference_at=ctx["reference_at"], parsed_origin_kind=ctx.get("origin_kind")
            )
            data.pop("clarification", None)
            data.pop("clarification_context", None)
            s.add(
                DraftRevision(
                    request_id=row.id,
                    revision=row.revision,
                    payload_cipher=self.vault.seal_json({"parsed": parsed, **meta}),
                )
            )
            row.status = "checking"
            row.card_version += 1
            await enqueue(s, row, "card")

        await self.mutate(job, save)
        return True  # The parse result is durable before validation or Google writes.

    async def check_write(self, job, req, p):
        async with self.sessions() as s:
            operation_row = await s.get(WriteOperation, req.id)
        operation = self.vault.open_json(operation_row.payload_cipher) if operation_row else None
        if operation:
            result = await self.events.get(operation)
            if result is not None:
                return await self.succeed(job, operation, result)
        if (
            self.settings.event_write_mode == "off"
            or self.settings.event_write_mode != p["write_mode"]
        ):
            raise GoogleProblem("disabled")
        if p["parsed"]["intent"] == "recurring" and not self.settings.recurring_enabled:
            raise GoogleProblem("recurring_disabled")
        account, calendars = await self.events.fresh_calendars(p.get("account"))
        writable = self.events.writable(calendars)
        try:
            unresolved = p.get("visual_dates", {}).get("unresolved_dates", [])
            if p["parsed"]["intent"] in ("single", "recurring"):
                if "date" in unresolved:
                    raise NeedsField("date", "full_date")
                if "until_date" in unresolved:
                    raise NeedsField("series_end", "series_end")
                if "end_date" in unresolved:
                    raise NeedsField("end_date", "end_date")
            draft = resolve_draft(p["parsed"], p, writable)
        except NeedsField as exc:
            if operation:
                raise GoogleProblem("write_uncertain") from None
            await self.transition(
                job,
                "unsupported" if exc.field == "unsupported" else "awaiting",
                awaiting_field=exc.field,
                reason=exc.reason,
                series_anchor=p.get("series_anchor"),
                calendars=[{"id": c["id"], "title": c["title"][:120]} for c in writable],
            )
            return False
        if datetime.fromisoformat(draft["start"]) <= now():
            if operation:
                raise GoogleProblem("write_uncertain")
            await self.transition(job, "awaiting", awaiting_field="date", reason="past")
            return False
        selected = next(c for c in writable if c["id"] == draft["calendar_id"])

        # Pin the first occurrence before any external availability read/retry.
        async def checkpoint(s, row, data):
            data.update(
                series_anchor=p.get("series_anchor"),
                resolved=draft,
                calendar_title=selected["title"],
            )

        if not await self.mutate(job, checkpoint):
            return False
        if operation and (
            selected["google_id"] != operation["google_id"] or account != operation["account"]
        ):
            raise GoogleProblem("write_uncertain")
        if operation and event_body(req.id, operation["body"]["id"], draft) != operation["body"]:
            raise GoogleProblem("write_uncertain")
        conflicts = await self.events.conflicts(
            calendars,
            draft["start"],
            draft.get("busy_until", draft["end"]),
            account,
            exclude=operation["body"]["id"] if operation else None,
            intervals=draft.get("intervals"),
        )
        keys = [c["key"] for c in conflicts]
        if set(keys) - set(p.get("approved_conflicts", [])):
            await self.transition(
                job,
                "conflict",
                conflicts=conflicts,
                conflict_keys=keys,
                resolved=draft,
                calendar_title=selected["title"],
                write_started=bool(operation),
                conflict_page=0,
            )
            return False
        event_id = operation_row.event_id if operation_row else uuid4().hex
        if not operation:
            operation = {
                "google_id": selected["google_id"],
                "account": account,
                "body": event_body(req.id, event_id, draft),
            }

        async def prepare(s, row, data):
            from sqlalchemy import select

            from app.db import Calendar, GoogleConnection

            # Detect menu/OAuth changes while the external availability read was running.
            conn = await s.get(GoogleConnection, row.owner_id)
            if not conn or conn.account_calendar_id != account:
                raise GoogleProblem("account_changed")
            current_busy = set(
                await s.scalars(
                    select(Calendar.id).where(
                        Calendar.owner_id == row.owner_id,
                        Calendar.account_id == account,
                        Calendar.busy.is_(True),
                    )
                )
            )
            if current_busy != {c["id"] for c in calendars if c["busy"]}:
                raise GoogleProblem("check_failed")
            saved = await s.get(WriteOperation, row.id)
            if saved is None:
                s.add(
                    WriteOperation(
                        request_id=row.id,
                        revision=row.revision,
                        event_id=event_id,
                        status="attempted",
                        payload_cipher=self.vault.seal_json(operation),
                    )
                )
            else:
                saved.status = "attempted"
            data.update(resolved=draft, calendar_title=selected["title"], account=account)
            row.status, row.card_version = "writing", row.card_version + 1
            await enqueue(s, row, "card")

        if not await self.mutate(job, prepare):
            return False
        # Stable ID and immutable body were committed before the first POST.
        try:
            result = await self.events.insert(operation)
        except GoogleProblem as exc:
            if exc.kind == "write_rejected":

                async def rejected(s, row, data):
                    saved = await s.get(WriteOperation, row.id)
                    saved.status = "rejected"
                    row.status, row.card_version = "error", row.card_version + 1
                    data.update(error="write_rejected", retryable=False)
                    await enqueue(s, row, "card")

                await self.mutate(job, rejected)
                return False
            raise
        return await self.succeed(job, operation, result)

    async def succeed(self, job, operation, result):
        result = confirmed_result(result, operation, job.request_id)

        async def saved(s, req, data):
            op = await s.get(WriteOperation, req.id)
            op.status, op.result_cipher = "succeeded", self.vault.seal_json(result)
            data["result"] = result
            data.pop("transcript_page", None)
            req.status, req.card_version = "succeeded", req.card_version + 1
            await enqueue(s, req, "card")

        await self.mutate(job, saved)
        return False

    async def deliver_card(self, job):
        async with self.sessions() as s:
            req = await s.get(EventRequest, job.request_id)
            if not req or req.delivered_version >= req.card_version:
                return False
            p = self.vault.open_json(req.payload_cipher)
            version = req.card_version
        if p.get("callback_id"):
            try:
                await self.bot.answer_callback_query(p["callback_id"])
            except TelegramBadRequest:
                pass
        rendered = card(req, p)
        kwargs = {
            "chat_id": req.owner_id,
            "text": rendered["text"],
            "reply_markup": InlineKeyboardMarkup.model_validate(rendered["reply_markup"]),
            "link_preview_options": LinkPreviewOptions(is_disabled=True),
        }
        message_id = req.card_message_id
        if message_id:
            try:
                await self.bot.edit_message_text(message_id=message_id, **kwargs)
            except TelegramBadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
        else:
            message_id = (await self.bot.send_message(**kwargs)).message_id
        repeat = False

        async def delivered(s, row, data):
            nonlocal repeat
            row.card_message_id, row.delivered_version = message_id, version
            repeat = row.card_version > version

        await self.mutate(job, delivered, allow_revision=True)
        return repeat
