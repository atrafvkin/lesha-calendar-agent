"""Durable album admission under the existing owner lock."""

from datetime import timedelta
from uuid import uuid4

from app.db import EventJob, EventRequest, ImageGroup, WriteOperation, now
from app.event_dialog import remember_input
from app.event_queue import enqueue, notice
from app.images import MAX_IMAGES, MAX_TOTAL, ImageProblem, group_key, image_metadata
from app.voice import source_metadata


class ImageInbox:
    def __init__(self, flow):
        self.flow = flow

    async def continuation(self, s, owner, update):
        msg = update.message
        if not msg or not msg.media_group_id:
            return False
        record = await s.get(ImageGroup, group_key(owner.id, msg.chat.id, msg.media_group_id))
        if record is None:
            return False
        req = await s.get(EventRequest, record.request_id)
        p = self.flow.vault.open_json(req.payload_cipher)
        batch = p["image_batches"][record.batch_index]
        if msg.message_id in batch["message_ids"]:
            return True
        if batch["status"] == "collecting" and req.status == "image_collecting":
            await self.append(s, req, p, batch, update)
        elif batch["status"] == "rejected":
            await notice(s, self.flow.vault, update.update_id, owner.id, "image_rejected")
        else:
            operation = await s.get(WriteOperation, req.id)
            if req.status not in ("succeeded", "cancelled", "unsupported") and not operation:
                req.revision += 1  # Fence a download, model response, or conflict check in flight.
                req.status = "error"
                batch["status"] = "rejected"
                p.update(error="image_late", retryable=False)
                await self.flow.changed(s, req, p)
            else:
                await notice(s, self.flow.vault, update.update_id, owner.id, "image_late_finished")
        return True

    async def accept(self, s, owner, update, active):
        flow, msg = self.flow, update.message
        if not flow.settings.image_enabled or flow.settings.event_write_mode == "off":
            await notice(s, flow.vault, update.update_id, owner.id, "image_disabled")
            return
        p = flow.vault.open_json(active.payload_cipher) if active else {}
        reply = bool(
            active
            and msg.reply_to_message
            and msg.reply_to_message.message_id == active.card_message_id
        )
        if active and (active.status != "awaiting" or not reply):
            await notice(s, flow.vault, update.update_id, owner.id, "image_reply")
            return
        if active and p["write_mode"] != flow.settings.event_write_mode:
            await notice(s, flow.vault, update.update_id, owner.id, "disabled")
            return
        if active and active.parse_calls >= 3:
            await notice(s, flow.vault, update.update_id, owner.id, "image_limit")
            return
        received = now()
        batch = {
            "media_group_id": msg.media_group_id,
            "role": "answer" if active else "new",
            "field": active.awaiting_field if active else None,
            "status": "collecting",
            "created_at": received.isoformat(),
            "ready_at": received.isoformat(),
            "message_ids": [],
            "items": [],
            "calls": 0,
            "download_attempts": 0,
        }
        if active:
            req = active
            req.revision += 1
            p.pop("approved_conflicts", None)
        else:
            p = {
                **source_metadata(msg, received, owner.timezone),
                "source_kind": "image",
                "text": "",
                "default_duration_minutes": owner.default_duration_minutes,
                "write_mode": flow.settings.event_write_mode,
                "flow_version": 2 if flow.settings.pending_enabled else 1,
            }
            req = EventRequest(
                id=uuid4().hex,
                owner_id=owner.id,
                update_id=update.update_id,
                revision=1,
                status="image_collecting",
                payload_cipher=flow.vault.seal_json(p),
                card_version=0,
            )
            s.add(req)
            if flow.settings.pending_enabled:
                owner.active_request_id = req.id
            await s.flush()
        req.status = "image_collecting"
        batches = p.setdefault("image_batches", [])
        batches.append(batch)
        if msg.media_group_id:
            s.add(
                ImageGroup(
                    id=group_key(owner.id, msg.chat.id, msg.media_group_id),
                    request_id=req.id,
                    batch_index=len(batches) - 1,
                )
            )
        await self.append(s, req, p, batch, update)

    async def append(self, s, req, p, batch, update):
        msg, flow = update.message, self.flow
        batch["message_ids"].append(msg.message_id)
        remember_input(p, msg)
        try:
            item = image_metadata(msg, now(), p["timezone_snapshot"])
            batch["items"].append(item)
            batch["items"].sort(key=lambda part: part["source_message_id"])
            all_items = [i for b in p["image_batches"] for i in b["items"]]
            if len(all_items) > MAX_IMAGES:
                raise ImageProblem("image_limit")
            if (
                sum(i.get("image", {}).get("bytes", i["file_size"] or 0) for i in all_items)
                > MAX_TOTAL
            ):
                raise ImageProblem("image_total")
            if sum(len(i["caption"]) for i in all_items) > 4000:
                raise ImageProblem("image_caption_limit")
        except ImageProblem as exc:
            batch["status"], req.status = "rejected", "error"
            p.update(error=exc.kind, retryable=False)
            await flow.changed(s, req, p)
            return
        if batch["media_group_id"]:
            from datetime import datetime

            started = datetime.fromisoformat(batch["created_at"])
            ready = min(
                started + timedelta(seconds=20),
                max(started + timedelta(seconds=8), now() + timedelta(seconds=6)),
            )
        else:
            ready = now()
        batch["ready_at"] = ready.isoformat()
        await flow.changed(s, req, p)
        await enqueue(s, req, "image")
        job = await s.get(EventJob, f"{req.id}:{req.revision}:image", with_for_update=True)
        if job.status == "pending":
            job.run_at = ready
