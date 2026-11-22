"""Request-scoped Telegram outbox and recoverable cleanup in encrypted PostgreSQL payloads."""

import hashlib
import json
from datetime import datetime, timedelta

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions

from app.db import EventRequest, ScheduleState, WriteOperation, now
from app.event_cards import card
from app.event_queue import enqueue
from app.schedule import wake_schedule

PROCESSING = {
    "patching",
    "edit_loading",
    "edit_checking",
    "mutating",
    "parsing",
    "transcribing",
    "voice_ready",
    "image_collecting",
    "image_parsing",
    "document_parsing",
    "checking",
    "writing",
}


def remember(payload, message_id, role, sent_at=None):
    if not isinstance(message_id, int) or message_id <= 0:
        return
    dialog = payload.setdefault("dialog", {})
    messages = dialog.setdefault("messages", {})
    key = str(message_id)
    if key not in messages:
        messages[key] = {"role": role, "sent_at": sent_at, "cleanup": "pending"}
    if role == "final":
        messages[key]["role"] = "final"


def remember_input(payload, message):
    remember(payload, message.message_id, "input", message.date.isoformat())


def adopt_known(req, payload):
    # Exact legacy IDs only. Legacy card age uses request creation as a conservative lower bound.
    remember(payload, payload.get("source_message_id"), "input", payload.get("received_at"))
    for voice in payload.get("voices", []):
        remember(payload, voice.get("source_message_id"), "input", voice.get("received_at"))
    for batch in payload.get("image_batches", []):
        for item in batch["items"]:
            remember(payload, item.get("source_message_id"), "input", item.get("received_at"))
    if not payload.get("dialog") or not payload["dialog"].get("final_message_id"):
        remember(payload, req.card_message_id, "question", req.created_at.isoformat())


def semantic_key(req, payload, rendered=None):
    rendered = rendered or card(req, payload)
    buttons = [
        [
            {
                k: (v.rsplit(":", 1)[-1] if k == "callback_data" and v.startswith("e:") else v)
                for k, v in b.items()
            }
            for b in row
        ]
        for row in rendered["reply_markup"]["inline_keyboard"]
    ]
    return hashlib.sha256(
        json.dumps(
            [req.status, rendered["text"], buttons, payload.get("conflict_keys")], sort_keys=True
        ).encode()
    ).hexdigest()


def current_button(req, payload, revision):
    if revision == req.revision:
        return True
    dialog = payload.get("dialog", {})
    return revision == dialog.get("button_revision") and dialog.get("last_key") == semantic_key(
        req, payload
    )


class DialogDelivery:
    def __init__(self, pipeline):
        self.pipe = pipeline

    async def deliver(self, job):
        pipe = self.pipe
        if pipe.settings.pending_enabled:
            from app.event_delivery import Delivery

            return await Delivery(pipe).deliver(job)
        async with pipe.sessions() as s:
            req = await s.get(EventRequest, job.request_id)
            if not req or req.delivered_version >= req.card_version:
                return False
            p = pipe.vault.open_json(req.payload_cipher)
            version = req.card_version
            op = await s.get(WriteOperation, req.id)
        if p.get("callback_id"):
            try:
                await pipe.bot.answer_callback_query(p["callback_id"])
            except TelegramBadRequest:
                pass
        final = req.status in ("succeeded", "cancelled", "deleted")
        if req.status == "succeeded" and (not op or op.status not in ("succeeded", "test_cleaned")):
            return True
        rendered = card(req, p)
        key = semantic_key(req, p, rendered)
        dialog = p.get("dialog", {})
        view = "transcript_page" in p
        receipt = final and not view
        suppress = req.status in PROCESSING or (dialog.get("last_key") == key and not view)
        final_id = dialog.get("final_message_id")
        if receipt and final_id:
            suppress = True
        message_id = req.card_message_id
        if not suppress:
            kwargs = dict(
                chat_id=req.owner_id,
                text=rendered["text"],
                reply_markup=InlineKeyboardMarkup.model_validate(rendered["reply_markup"]),
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                parse_mode=rendered.get("parse_mode"),
            )
            message_id = (await pipe.bot.send_message(**kwargs)).message_id

        async def saved(s, row, data):
            adopt_known(row, data)
            current = data.setdefault("dialog", {})
            row.delivered_version = version
            if not suppress:
                remember(data, message_id, "final" if receipt else "question", now().isoformat())
                current.update(
                    last_key=key, button_revision=req.revision, view="transcript_page" in p
                )
                row.card_message_id = message_id
                if receipt:
                    current["final_message_id"] = message_id
            if receipt and final_id and suppress:
                row.card_message_id = final_id
            if (
                row.status in ("succeeded", "cancelled", "deleted")
                and current.get("final_message_id")
                and not view
            ):
                await enqueue(s, row, "cleanup")
                await wake_schedule(s, pipe.settings)

        await pipe.mutate(job, saved, allow_revision=True)
        return False

    async def cleanup(self, job):
        pipe = self.pipe
        async with pipe.sessions() as s:
            req = await s.get(EventRequest, job.request_id)
            if not req or req.status not in ("succeeded", "cancelled", "deleted"):
                return False
            p = pipe.vault.open_json(req.payload_cipher)
            final_id = p.get("dialog", {}).get("final_message_id")
            op = await s.get(WriteOperation, req.id)
            if not final_id or (
                req.status == "succeeded"
                and (not op or op.status not in ("succeeded", "test_cleaned"))
            ):
                return False
        remove_final, retry_final = False, False
        if pipe.settings.schedule_enabled and not p.get("action_receipt"):
            async with pipe.sessions() as s:
                state = await s.get(ScheduleState, req.owner_id)
                snapshot = pipe.vault.open_json(state.payload_cipher) if state else {}
            final_item = p["dialog"].get("messages", {}).get(str(final_id), {})
            stamp = final_item.get("sent_at")
            if final_item.get("cleanup") == "pending" and stamp:
                ready_at = datetime.fromisoformat(stamp) + timedelta(seconds=30)
                success = snapshot.get("last_success_at")
                remove_final = bool(
                    snapshot.get("delivery") == "delivered"
                    and not snapshot.get("unavailable")
                    and success
                    and datetime.fromisoformat(success) >= datetime.fromisoformat(stamp)
                    and now() >= ready_at
                )
                retry_final = not remove_final
        items = [
            (key, value)
            for key, value in p["dialog"].get("messages", {}).items()
            if value["cleanup"] == "pending"
            and (remove_final or (value["role"] != "final" and int(key) != final_id))
        ]
        for key, item in items[:20]:
            # Lease check immediately before each external delete.
            if not await pipe.mutate(job, lambda_action, allow_revision=True):
                return False
            stamp = item.get("sent_at")
            if not stamp:
                outcome = "unknown_age"
            elif now() - datetime.fromisoformat(stamp) >= timedelta(hours=48):
                outcome = "expired"
            else:
                try:
                    await pipe.bot.delete_message(chat_id=req.owner_id, message_id=int(key))
                    outcome = "deleted"
                except (TelegramBadRequest, TelegramForbiddenError):
                    outcome = "not_deletable"
                except TelegramAPIError:
                    if job.attempts < 3:
                        return True
                    outcome = "unavailable"

            async def checkpoint(s, row, data, identifier=key, result=outcome):
                data["dialog"]["messages"][identifier]["cleanup"] = result

            if not await pipe.mutate(job, checkpoint, allow_revision=True):
                return False
        if retry_final:
            return now() + timedelta(seconds=30)
        return len(items) > 20


async def lambda_action(s, row, data):
    pass
