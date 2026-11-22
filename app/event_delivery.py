"""New workflow outbox: send intent, receipt, timer acknowledgement and unknown result."""

import hashlib
from datetime import datetime, timedelta

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions
from sqlalchemy import select

from app.db import EventRequest, UnreadItem, WriteOperation, now
from app.event_cards import card
from app.event_dialog import PROCESSING, adopt_known, remember, semantic_key
from app.event_queue import enqueue
from app.pending import arm
from app.schedule import wake_schedule


class Delivery:
    def __init__(self, pipe):
        self.pipe = pipe

    async def deliver(self, job):
        pipe = self.pipe
        async with pipe.sessions() as session:
            req = await session.get(EventRequest, job.request_id)
            if not req:
                return False
            data = pipe.vault.open_json(req.payload_cipher)
            op = await session.get(WriteOperation, req.id)
        if data.get("ready", {}).get("clock_edit") and req.status == "ready":
            return await self.correct_clock(job, req, data)
        if req.delivered_version >= req.card_version:
            return False
        if req.status == "succeeded" and (not op or op.status not in ("succeeded", "test_cleaned")):
            return True
        if data.get("callback_id"):
            try:
                await pipe.bot.answer_callback_query(data["callback_id"])
            except TelegramBadRequest:
                pass
        version, revision = req.card_version, req.revision
        view = "transcript_page" in data
        receipt = req.status in ("succeeded", "cancelled", "deleted") and not view
        if req.status == "ready" and not data["ready"].get("shown_deadline"):
            data["ready"]["shown_deadline"] = (now() + timedelta(hours=1)).isoformat()
        rendered = card(req, data)
        key = semantic_key(req, data, rendered)
        suppress = req.status in PROCESSING or data.get("dialog", {}).get("last_key") == key
        outbox_key = f"{revision}:{version}"
        current = data.get("outbox", {})
        if current.get("key") == outbox_key and current.get("state") in ("sending", "unknown"):

            async def unknown(session, row, payload):
                if row.revision == revision:
                    payload["outbox"]["state"] = "unknown"
                    row.delivered_version = max(row.delivered_version, version)
                    identifier = payload.get("receipt_unread_id")
                    if identifier:
                        item = await session.get(UnreadItem, identifier)
                        if item:
                            item.delivery = "uncertain"

            await pipe.mutate(job, unknown, allow_revision=True)
            return False
        identifier = hashlib.md5(f"{req.id}:{revision}".encode(), usedforsecurity=False).hexdigest()

        allowed = [False]

        async def intent(session, row, payload):
            if row.revision != revision or row.card_version != version:
                return
            allowed[0] = True
            if req.status == "ready":
                payload["ready"] = data["ready"]
            if not suppress:
                payload["outbox"] = dict(key=outbox_key, state="sending", revision=revision)
            if receipt and req.status == "succeeded":
                payload.update(action_receipt=True, receipt_unread_id=identifier)
                if await session.get(UnreadItem, identifier) is None:
                    session.add(
                        UnreadItem(
                            id=identifier,
                            owner_id=row.owner_id,
                            kind="created",
                            request_id=row.id,
                            delivery="sending",
                            payload_cipher=pipe.vault.seal_json(
                                dict(
                                    title=payload["resolved"]["summary"],
                                    revision=revision,
                                    messages={},
                                )
                            ),
                        )
                    )
                    await wake_schedule(session, pipe.settings)

        if not await pipe.mutate(job, intent, allow_revision=True):
            return False
        if not allowed[0]:
            return False
        message_id = req.card_message_id
        if not suppress:
            try:
                message_id = (
                    await pipe.bot.send_message(
                        chat_id=req.owner_id,
                        text=rendered["text"],
                        parse_mode=rendered.get("parse_mode"),
                        reply_markup=InlineKeyboardMarkup.model_validate(rendered["reply_markup"]),
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
                ).message_id
            except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):

                async def rejected(session, row, payload):
                    if payload.get("outbox", {}).get("key") == outbox_key:
                        payload["outbox"]["state"] = "rejected"

                await pipe.mutate(job, rejected, allow_revision=True)
                raise
        acknowledged = now()
        clock_edit = False
        if req.status == "ready" and not suppress and not data["ready"].get("deadline"):
            actual = acknowledged + timedelta(hours=1)
            shown = datetime.fromisoformat(data["ready"]["shown_deadline"])
            clock_edit = actual.strftime("%H:%M") != shown.strftime("%H:%M")

        async def saved(session, row, payload):
            adopt_known(row, payload)
            if not suppress:
                remember(
                    payload,
                    message_id,
                    "final" if receipt else "question",
                    acknowledged.isoformat(),
                )
            if row.revision != revision or row.card_version != version:
                return
            dialog = payload.setdefault("dialog", {})
            row.delivered_version = max(row.delivered_version, version)
            if not suppress:
                payload["outbox"]["state"] = "sent"
                row.card_message_id = message_id
                dialog.update(last_key=key, button_revision=revision, view=view)
                if receipt:
                    dialog["final_message_id"] = message_id
            if (
                req.status == "ready"
                and not suppress
                and not view
                and not payload["ready"].get("deadline")
            ):
                if clock_edit:
                    payload["ready"].update(
                        deadline=(acknowledged + timedelta(hours=1)).isoformat(),
                        acknowledged_at=acknowledged.isoformat(),
                        clock_edit=True,
                    )
                else:
                    await arm(session, row, payload, acknowledged)
            if receipt and message_id:
                if req.status == "succeeded":
                    from app.unread import register_view

                    item = await session.get(UnreadItem, identifier)
                    item.delivery = "sent"
                    await register_view(session, identifier, message_id, pipe.vault)
                    old_items = await session.scalars(
                        select(UnreadItem).where(
                            UnreadItem.request_id == row.id,
                            UnreadItem.id != identifier,
                            UnreadItem.read_at.is_(None),
                        )
                    )
                    for old in old_items:
                        old.read_at = acknowledged
                await enqueue(session, row, "cleanup")
                await wake_schedule(session, pipe.settings)

        await pipe.mutate(job, saved, allow_revision=True)
        return clock_edit

    async def correct_clock(self, job, req, data):
        rendered = card(req, data)
        try:
            await self.pipe.bot.edit_message_text(
                chat_id=req.owner_id,
                message_id=req.card_message_id,
                text=rendered["text"],
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup.model_validate(rendered["reply_markup"]),
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise

        async def acknowledged(session, row, payload):
            if row.status == "ready" and row.revision == req.revision:
                payload["ready"]["clock_edit"] = False
                await arm(
                    session,
                    row,
                    payload,
                    datetime.fromisoformat(payload["ready"]["acknowledged_at"]),
                )

        await self.pipe.mutate(job, acknowledged, allow_revision=True)
        return False
