"""Explicit request selection, independent from all other ready timers."""

import re

from sqlalchemy import select

from app.db import EventJob, EventRequest, TelegramUpdate
from app.event_dialog import remember
from app.voice import source_metadata


async def ambiguous(flow, session, owner, update, text):
    if not re.search(r"\b(е[её]|его|эту|эту встречу|этот слот)\b", text.lower()):
        return False
    candidates = list(
        await session.scalars(
            select(EventRequest)
            .where(
                EventRequest.owner_id == owner.id, EventRequest.status.in_(("ready", "awaiting"))
            )
            .order_by(EventRequest.created_at.desc())
        )
    )
    candidates = [
        r
        for r in candidates
        if flow.vault.open_json(r.payload_cipher).get("parsed")
        and flow.vault.open_json(r.payload_cipher).get("edit_mode") != "created"
    ]
    if len(candidates) < 2:
        return False
    from app.db import now

    await session.flush()
    recorded = await session.get(TelegramUpdate, update.update_id)
    context = source_metadata(update.message, now(), owner.timezone)
    recorded.response_cipher = flow.vault.seal_json(
        dict(
            selector=dict(
                text=text,
                context=context,
                message_id=update.message.message_id,
                candidates={r.id: r.revision for r in candidates},
                consumed=False,
            )
        )
    )
    session.add(
        EventJob(
            id=f"choice:{update.update_id}",
            kind="notice",
            revision=1,
            payload_cipher=flow.vault.seal_json(
                dict(
                    owner_id=owner.id,
                    callback_id=None,
                    custom=dict(
                        text="❓ какую заявку изменить?",
                        reply_markup=dict(
                            inline_keyboard=[
                                [
                                    dict(
                                        text=flow.vault.open_json(r.payload_cipher)["parsed"][
                                            "summary"
                                        ][:55]
                                        or "заявка",
                                        callback_data=f"p:choose:{update.update_id}:{r.id}",
                                    )
                                ]
                                for r in candidates[:12]
                            ]
                        ),
                    ),
                )
            ),
        )
    )
    return True


async def render(session, owner, data, vault, settings):
    from app.event_flow import EventFlow

    parts = data.split(":")
    if parts[1] in ("open", "choose"):
        req = await session.get(EventRequest, parts[-1])
        if (
            not req
            or req.owner_id != owner.id
            or req.status not in ("ready", "awaiting", "conflict", "error")
        ):
            return dict(
                text="эта заявка уже изменилась", reply_markup={"inline_keyboard": []}, dismiss=True
            )
        payload = vault.open_json(req.payload_cipher)
        if parts[1] == "choose":
            recorded = (
                await session.get(TelegramUpdate, int(parts[2])) if parts[2].isdigit() else None
            )
            selection = (
                vault.open_json(recorded.response_cipher).get("selector", {})
                if recorded and recorded.owner_id == owner.id
                else {}
            )
            if (
                selection.get("consumed")
                or selection.get("candidates", {}).get(req.id) != req.revision
            ):
                return dict(
                    text="выбор устарел, откройте заявки",
                    reply_markup={"inline_keyboard": []},
                    dismiss=True,
                )
            if selection.get("choice_message_id"):
                remember(
                    payload,
                    selection["choice_message_id"],
                    "question",
                    selection["context"]["received_at"],
                )
            selection["consumed"] = True
            recorded.response_cipher = vault.seal_json({"selector": selection})
            req.revision += 1
            req.status = "patching"
            payload.update(
                patch_text=selection["text"],
                patch_context=selection["context"],
                patch_calls=0,
                edit_mode="draft",
            )
            payload.pop("ready", None)
            payload.pop("approved_conflicts", None)
            payload.pop("write_authorized_revision", None)
            remember(payload, selection["message_id"], "input", selection["context"]["received_at"])
        elif req.status == "ready":
            req.revision += 1
            req.status, req.awaiting_field = "awaiting", "edit"
            payload.update(reason="edit", edit_mode="draft", patch_calls=0)
            payload.pop("ready", None)
            payload.pop("write_authorized_revision", None)
        owner.active_request_id = req.id
        payload.setdefault("dialog", {}).pop("last_key", None)
        await EventFlow(settings, None, vault).changed(
            session, req, payload, work=req.status == "patching"
        )
        return dict(text="заявка выбрана", reply_markup={"inline_keyboard": []}, dismiss=True)
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    requests = list(
        await session.scalars(
            select(EventRequest)
            .where(
                EventRequest.owner_id == owner.id,
                EventRequest.status.not_in(("succeeded", "cancelled", "unsupported", "deleted")),
            )
            .order_by(EventRequest.created_at.desc())
        )
    )
    page = min(page, max(0, (len(requests) - 1) // 8))
    rows = []
    for req in requests[page * 8 : (page + 1) * 8]:
        payload = vault.open_json(req.payload_cipher)
        title = (payload.get("parsed") or {}).get("summary") or "заявка"
        if req.status in ("ready", "awaiting", "conflict", "error"):
            rows.append(
                [
                    dict(
                        text=("изменить: " if req.status == "ready" else "продолжить: ")
                        + title[:45],
                        callback_data=f"p:open:{req.id}",
                    )
                ]
            )
    if len(requests) > 8:
        rows.append(
            [dict(text="дальше", callback_data=f"p:list:{(page + 1) % ((len(requests) + 7) // 8)}")]
        )
    rows.append([dict(text="меню", callback_data="menu")])
    return dict(
        text=f"незавершённые заявки: {len(requests)}. таймеры продолжают работать."
        if requests
        else "незавершённых заявок нет",
        reply_markup={"inline_keyboard": rows},
    )
