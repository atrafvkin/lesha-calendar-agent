"""Fast, transactional inbox for owner text and revision-scoped callbacks."""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select

from app.calendar_choice import calendar_answer
from app.db import (
    DraftRevision,
    EventRequest,
    TelegramUpdate,
    WriteOperation,
    ensure_owner,
    lock_owner,
    now,
)
from app.event_dialog import current_button, remember_input
from app.event_documents import DocumentInbox, select_document
from app.event_images_inbox import ImageInbox
from app.event_queue import enqueue, notice
from app.event_rules import clear_field_evidence, simple_answer, unsupported_source
from app.image_dates import clear_visual_answer
from app.pdfs import is_pdf
from app.security import authorized
from app.urls import message_urls
from app.voice import MAX_VOICES, SIMPLE_FIELDS, VoiceProblem, source_metadata, voice_metadata

TERMINAL = ("succeeded", "cancelled", "unsupported", "deleted")


class EventFlow:
    def __init__(self, settings, sessions, vault):
        self.settings, self.sessions, self.vault = settings, sessions, vault
        self.images = ImageInbox(self)
        self.documents = DocumentInbox(self)

    async def changed(self, s, req, payload, work=False):
        if self.settings.pending_enabled:
            payload["flow_version"] = 2
        if payload.get("edit_mode") == "created" and req.status == "checking":
            req.status = "edit_checking"
        payload.pop("transcript_page", None)
        req.payload_cipher = self.vault.seal_json(payload)
        req.card_version += 1
        req.updated_at = now()
        await enqueue(s, req, "card")
        if work:
            if req.status == "checking" and payload.get("parsed"):
                s.add(
                    DraftRevision(
                        request_id=req.id,
                        revision=req.revision,
                        payload_cipher=self.vault.seal_json(
                            {"parsed": payload["parsed"], "source": "deterministic"}
                        ),
                    )
                )
            await enqueue(s, req)

    async def accept_voice(self, s, owner, update, active):
        msg = update.message
        if not self.settings.voice_enabled or self.settings.event_write_mode == "off":
            await notice(s, self.vault, update.update_id, owner.id, "voice_disabled")
            return
        p = self.vault.open_json(active.payload_cipher) if active else {}
        reply = bool(
            active
            and msg.reply_to_message
            and msg.reply_to_message.message_id == active.card_message_id
        )
        if active and (active.status != "awaiting"):
            await notice(
                s, self.vault, update.update_id, owner.id, "active_request", request=active
            )
            return
        if active and p.get("write_mode") != self.settings.event_write_mode:
            await notice(s, self.vault, update.update_id, owner.id, "disabled")
            return
        if len(p.get("voices", [])) >= MAX_VOICES or (
            active
            and reply
            and active.parse_calls >= 3
            and active.awaiting_field not in SIMPLE_FIELDS
        ):
            await notice(s, self.vault, update.update_id, owner.id, "voice_limit", request=active)
            return
        received = now()
        try:
            item = voice_metadata(
                msg,
                received,
                p.get("timezone_snapshot", owner.timezone),
                role="answer" if active else "new",
                reply=reply,
                field=active.awaiting_field if active else None,
            )
        except VoiceProblem as exc:
            await notice(s, self.vault, update.update_id, owner.id, exc.kind)
            return
        if active:
            active.revision += 1
            active.status = "transcribing"
            p.pop("approved_conflicts", None)
            p.setdefault("voices", []).append(item)
            remember_input(p, msg)
            await self.changed(s, active, p)
            req = active
        else:
            p = {
                **source_metadata(msg, received, owner.timezone),
                "text": "",
                "default_duration_minutes": owner.default_duration_minutes,
                "write_mode": self.settings.event_write_mode,
                "flow_version": 2 if self.settings.pending_enabled else 1,
                "voices": [item],
            }
            remember_input(p, msg)
            req = EventRequest(
                id=uuid4().hex,
                owner_id=owner.id,
                update_id=update.update_id,
                revision=1,
                status="transcribing",
                payload_cipher=self.vault.seal_json(p),
                card_version=1,
            )
            s.add(req)
            if self.settings.pending_enabled:
                owner.active_request_id = req.id
            await s.flush()
            await enqueue(s, req, "card")
        await enqueue(s, req, "voice")

    async def accept(self, update):
        if not authorized(update, self.settings.owner_telegram_id):
            return True
        cb, msg = update.callback_query, update.message
        text = (msg.text or "").strip() if msg else ""
        command = text.split()[0].split("@")[0] if text.startswith("/") else ""
        if cb and not (cb.data or "").startswith("e:"):
            return False
        if command and command not in ("/new", "/cancel"):
            return False
        async with self.sessions.begin() as s:
            await lock_owner(s, self.settings.owner_telegram_id)
            owner = await ensure_owner(s, self.settings.owner_telegram_id)
            if not cb and owner.edit_calendar_id and owner.edit_expires_at > now() and not command:
                return False  # Explicit calendar-purpose entry belongs to the existing menu.
            if await s.get(TelegramUpdate, update.update_id):
                return True
            s.add(
                TelegramUpdate(
                    update_id=update.update_id,
                    owner_id=owner.id,
                    status="completed",
                    response_cipher=self.vault.seal_json({"event_inbox": True}),
                    completed_at=now(),
                )
            )
            if cb:
                await self.callback(s, owner, update)
                return True
            if self.settings.pending_enabled:
                active = (
                    await s.get(EventRequest, owner.active_request_id)
                    if owner.active_request_id
                    else None
                )
                if active and active.status in (*TERMINAL, "ready"):
                    owner.active_request_id, active = None, None
            else:
                active = await s.scalar(
                    select(EventRequest)
                    .where(
                        EventRequest.owner_id == owner.id,
                        EventRequest.status.not_in(TERMINAL),
                    )
                    .order_by(EventRequest.created_at.desc())
                    .limit(1)
                )
            if await self.images.continuation(s, owner, update):
                return True
            pending_write = await s.get(WriteOperation, active.id) if active else None
            if (
                active
                and (command != "/new" or not self.settings.pending_enabled)
                and (
                    active.status in ("writing", "uncertain", "mutating", "mutation_unknown")
                    or (
                        pending_write
                        and pending_write.status not in ("rejected", "succeeded", "test_cleaned")
                    )
                )
            ):
                await notice(
                    s, self.vault, update.update_id, owner.id, "write_in_progress", request=active
                )
                return True
            if command == "/cancel":
                if active:
                    active.revision += 1
                    p = self.vault.open_json(active.payload_cipher)
                    if p.get("edit_mode") == "created":
                        p["edit"]["action"] = "cancel"
                        active.status = "edit_loading"
                        await enqueue(s, active, "mutation")
                    else:
                        active.status = "cancelled"
                    remember_input(p, msg)
                    await self.changed(s, active, p)
                else:
                    await notice(s, self.vault, update.update_id, owner.id, "no_active")
                return True
            if command == "/new":
                if active and not self.settings.pending_enabled:
                    active.revision += 1
                    active.status = "cancelled"
                    await self.changed(s, active, self.vault.open_json(active.payload_cipher))
                owner.active_request_id = None
                active = None
                owner.edit_calendar_id, owner.edit_expires_at = None, None
                text = text.partition(" ")[2].strip()
                if not text:
                    await notice(s, self.vault, update.update_id, owner.id, "new_prompt")
                    return True
            if is_pdf(msg):
                await self.documents.accept(s, owner, update, active)
                return True
            if msg.photo or msg.document or msg.media_group_id:
                await self.images.accept(s, owner, update, active)
                return True
            if msg.voice and not msg.caption:
                await self.accept_voice(s, owner, update, active)
                return True
            if (
                not text
                or len(text) > 4000
                or msg.caption
                or msg.photo
                or msg.document
                or msg.audio
                or msg.video_note
                or msg.voice
            ):
                await notice(s, self.vault, update.update_id, owner.id, "unsupported_input")
                return True
            urls = message_urls(msg)
            if urls:
                await self.documents.accept(s, owner, update, active, urls=urls)
                return True
            if self.settings.pending_enabled:
                from app.pending_ui import ambiguous

                if await ambiguous(self, s, owner, update, text):
                    return True
            if active:
                p = self.vault.open_json(active.payload_cipher)
                answer = (
                    simple_answer(
                        p["parsed"],
                        active.awaiting_field,
                        text,
                        source_metadata(msg, now(), p["timezone_snapshot"])["reference_at"],
                        p["timezone_snapshot"],
                        p["received_at"],
                    )
                    if p.get("parsed")
                    else None
                )
                if p.get("parsed") and active.awaiting_field == "calendar":
                    answer = calendar_answer(
                        p["parsed"],
                        text,
                        p.get("calendars", []),
                        self.settings.profile,
                        owner.default_calendar_id,
                    )
                if active.status == "awaiting":
                    remember_input(p, msg)
                    if answer and (active.awaiting_field != "date" or answer.get("date")):
                        clear_visual_answer(p, active.awaiting_field)
                    previous_field = active.awaiting_field
                    active.revision += 1
                    active.awaiting_field = None
                    p.pop("approved_conflicts", None)
                    if previous_field in ("edit", "created_edit") and self.settings.pending_enabled:
                        p["patch_text"] = text
                        p["patch_context"] = source_metadata(msg, now(), p["timezone_snapshot"])
                        active.status = "patching"
                    elif answer:
                        p["parsed"], active.status = answer, "checking"
                        if p.get("edit_mode") == "created":
                            p["patch_fields"] = list(
                                set(p.get("patch_fields", [])) | {previous_field}
                            )
                    elif p.get("edit_mode") == "created":
                        p["patch_text"] = text
                        p["patch_context"] = source_metadata(msg, now(), p["timezone_snapshot"])
                        active.status = "patching"
                    elif active.parse_calls < 3:
                        p["clarification"] = text
                        p["clarification_field"] = previous_field
                        p["clarification_context"] = {
                            k: v
                            for k, v in source_metadata(msg, now(), p["timezone_snapshot"]).items()
                            if k in ("received_at", "reference_at", "source_kind", "origin_kind")
                        }
                        active.status = "parsing"
                    else:
                        active.status = "awaiting"
                        active.awaiting_field = previous_field
                    await self.changed(s, active, p, work=active.status != "error")
                else:
                    await notice(
                        s, self.vault, update.update_id, owner.id, "active_request", request=active
                    )
                return True
            if self.settings.event_write_mode == "off":
                await notice(s, self.vault, update.update_id, owner.id, "disabled")
                return True
            received = now()
            payload = {
                **source_metadata(msg, received, owner.timezone),
                "text": text,
                "default_duration_minutes": owner.default_duration_minutes,
                "write_mode": self.settings.event_write_mode,
                "flow_version": 2 if self.settings.pending_enabled else 1,
            }
            remember_input(payload, msg)
            req = EventRequest(
                id=uuid4().hex,
                owner_id=owner.id,
                update_id=update.update_id,
                revision=1,
                status="unsupported" if unsupported_source(text) else "parsing",
                payload_cipher=self.vault.seal_json(payload),
                card_version=1,
            )
            s.add(req)
            if self.settings.pending_enabled:
                owner.active_request_id = req.id
            await s.flush()
            await enqueue(s, req, "card")
            if req.status == "parsing":
                await enqueue(s, req)
        return True

    async def callback(self, s, owner, update):
        cb = update.callback_query
        parts = cb.data.split(":")
        req = await s.get(EventRequest, parts[1]) if len(parts) == 4 else None
        if (
            not req
            or req.owner_id != owner.id
            or not parts[2].isdigit()
            or not current_button(req, self.vault.open_json(req.payload_cipher), int(parts[2]))
            or not await self.known_message(s, req, cb.message.message_id)
        ):
            await notice(s, self.vault, update.update_id, owner.id, "stale", cb.id)
            return
        p, action = self.vault.open_json(req.payload_cipher), parts[3]
        if action == "transcript_back" or action.startswith("transcript."):
            from app.event_cards import transcript_pages

            pages = transcript_pages(p)
            page = action.partition(".")[2]
            if pages and (action == "transcript_back" or page.isdigit() and int(page) < len(pages)):
                if action == "transcript_back":
                    p.pop("transcript_page", None)
                else:
                    p["transcript_page"] = int(page)
                p["callback_id"] = cb.id
                req.payload_cipher = self.vault.seal_json(p)
                req.card_version += 1
                await enqueue(s, req, "card")
            return
        if self.settings.pending_enabled:
            from app.event_mutations import callback as mutation_callback

            if await mutation_callback(self, s, owner, update, req, p, action):
                return
            if action == "new":
                owner.active_request_id = None
                await notice(s, self.vault, update.update_id, owner.id, "new_prompt", cb.id)
                return
            if action == "resume" and req.status in ("awaiting", "conflict", "error"):
                owner.active_request_id = req.id
                p.setdefault("dialog", {}).pop("last_key", None)
                p["callback_id"] = cb.id
                await self.changed(s, req, p)
                return
            if action in ("add_now", "edit") and req.status == "ready":
                req.revision += 1
                p["callback_id"] = cb.id
                p.pop("ready", None)
                if action == "add_now":
                    req.status = "checking"
                    p["write_authorized_revision"] = req.revision
                else:
                    req.status, req.awaiting_field = "awaiting", "edit"
                    p.update(reason="edit", edit_mode="draft", patch_calls=0)
                    p.pop("write_authorized_revision", None)
                    owner.active_request_id = req.id
                await self.changed(s, req, p, work=action == "add_now")
                return
        if req.status in TERMINAL:
            await notice(s, self.vault, update.update_id, owner.id, "stale", cb.id)
            return
        owner.edit_calendar_id, owner.edit_expires_at = None, None
        operation = await s.get(WriteOperation, req.id)
        if req.status in ("writing", "uncertain") and action != "reconcile":
            await notice(s, self.vault, update.update_id, owner.id, "write_in_progress", cb.id)
            return
        work = False
        if action.startswith("doc.") and req.status == "document_select" and not operation:
            selected = action.partition(".")[2]
            if not selected.isdigit() or int(selected) >= len(p["document"]["candidates"]):
                return
            if (
                not getattr(self.settings, p["source_kind"] + "_enabled")
                or p["write_mode"] != self.settings.event_write_mode
            ):
                return
            req.revision += 1
            p["callback_id"] = cb.id
            await select_document(s, req, p, int(selected), self.vault)
            await self.changed(s, req, p)
            await enqueue(s, req)
            return
        if action.startswith("page.") and req.status == "conflict":
            page = action[5:]
            if page.isdigit() and int(page) < (len(p.get("conflicts", [])) + 3) // 4:
                p.update(conflict_page=int(page), callback_id=cb.id)
                await self.changed(s, req, p)
            return
        if action == "cancel" and (not operation or operation.status == "rejected"):
            req.status = "cancelled"
        elif (
            action.startswith("cal.")
            and req.status == "awaiting"
            and req.awaiting_field == "calendar"
        ):
            identifier = action[4:]
            if not identifier.isdigit() or int(identifier) not in {
                c["id"] for c in p.get("calendars", [])
            }:
                return
            clear_field_evidence(p["parsed"], "calendar")
            p["parsed"].setdefault("field_evidence", []).append(
                dict(field="calendar", source="explicit", excerpt="owner calendar button")
            )
            p["parsed"]["calendar_id"] = int(identifier)
            p["parsed"]["ambiguities"] = []
            req.status, work = "checking", True
        elif action == "anyway" and req.status == "conflict":
            p["approved_conflicts"] = p["conflict_keys"]
            req.status, work = "checking", True
        elif action == "time" and req.status == "conflict" and not operation:
            p.pop("approved_conflicts", None)
            if p.get("resolved"):
                draft = p["resolved"]
                p["parsed"]["duration_minutes"] = int(
                    (
                        datetime.fromisoformat(draft["end"]).astimezone(UTC)
                        - datetime.fromisoformat(draft["start"]).astimezone(UTC)
                    ).total_seconds()
                    // 60
                )
                p["parsed"]["end_time"], p["parsed"]["end_date"] = None, None
            req.status, req.awaiting_field, p["reason"] = "awaiting", "time", "time"
        elif action == "retry" and req.status == "error" and p.get("retryable") and not operation:
            if p.get("document_error"):
                req.revision += 1
                req.status = "document_parsing"
                p["callback_id"] = cb.id
                await self.changed(s, req, p)
                await enqueue(s, req, "document")
                return
            if p.get("image_error"):
                req.revision += 1
                req.status = "image_parsing"
                p["callback_id"] = cb.id
                await self.changed(s, req, p)
                await enqueue(s, req, "image")
                return
            if p.get("voice_error"):
                req.revision += 1
                req.status = "transcribing"
                p["callback_id"] = cb.id
                await self.changed(s, req, p)
                await enqueue(s, req, "voice")
                return
            req.status, work = ("checking" if p.get("parsed") else "parsing"), True
        elif action == "reconcile" and req.status == "uncertain" and operation:
            req.status, work = "writing", True
        else:
            await notice(s, self.vault, update.update_id, owner.id, "stale", cb.id)
            return
        if p.get("edit_mode") == "created" and action.startswith("cal."):
            p["patch_fields"] = list(set(p.get("patch_fields", [])) | {"calendar"})
        req.revision += 1
        if self.settings.pending_enabled:
            if action == "anyway":
                p["write_authorized_revision"] = req.revision
            if req.status == "awaiting":
                owner.active_request_id = req.id
            if req.status == "cancelled" and owner.active_request_id == req.id:
                owner.active_request_id = None
        p["callback_id"] = cb.id
        await self.changed(s, req, p, work=work)

    async def known_message(self, session, req, message_id):
        from app.event_mutations import known_message

        return await known_message(session, req, message_id, self.vault)
