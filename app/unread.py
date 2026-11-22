"""Durable unread results. Acknowledgement never changes a Google event."""

from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import func, select

from app.db import EventRequest, UnreadItem, lock_owner, now


def markup(identifier):
    return {"inline_keyboard": [[{"text": "увидел", "callback_data": f"n:ack:{identifier}"}]]}


async def count(session, owner_id):
    return await session.scalar(
        select(func.count())
        .select_from(UnreadItem)
        .where(UnreadItem.owner_id == owner_id, UnreadItem.read_at.is_(None))
    )


async def schedule_markup(session, owner_id):
    total = await count(session, owner_id)
    return (
        {"inline_keyboard": [[{"text": f"изменения · {total}", "callback_data": "n:list:0"}]]}
        if total
        else {"inline_keyboard": []}
    )


async def render(session, owner, data, vault, settings):
    from app.calendar_sync import render_changes, wake_sync
    from app.schedule import wake_schedule

    parts = data.split(":")
    action, key = parts[1], parts[2] if len(parts) > 2 else "0"
    if action == "ack":
        row = await session.get(UnreadItem, key)
        if row and row.owner_id == owner.id:
            row.read_at = row.read_at or now()
            await wake_schedule(session, settings)
            await wake_sync(session, settings)
        return {"text": "просмотрено", "reply_markup": {"inline_keyboard": []}, "dismiss": True}
    if action == "show":
        row = await session.get(UnreadItem, key)
        if row and row.owner_id == owner.id and not row.read_at:
            payload = vault.open_json(row.payload_cipher)
            if row.kind == "created":
                from app.event_cards import card

                req = await session.get(EventRequest, row.request_id)
                if req:
                    result = card(req, vault.open_json(req.payload_cipher))
                    result["unread_id"] = row.id
                    return result
            if row.kind == "changes":
                changes = list(payload["changes"].items())
                page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
                page = max(0, min(page, len(changes) - 1))
                text = render_changes(dict(changes[page : page + 1]), owner.timezone)
                rows = markup(row.id)["inline_keyboard"]
                if len(changes) > 1:
                    rows.append(
                        [
                            {
                                "text": f"дальше · {page + 1}/{len(changes)}",
                                "callback_data": f"n:show:{key}:{(page + 1) % len(changes)}",
                            }
                        ]
                    )
                rows.append([{"text": "к списку", "callback_data": "n:list:0"}])
                return {
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": rows},
                    "unread_id": row.id,
                }
    page = int(key) if action == "list" and key.isdigit() else 0
    total = await count(session, owner.id)
    page = min(page, max(0, (total - 1) // 8))
    items = list(
        await session.scalars(
            select(UnreadItem)
            .where(UnreadItem.owner_id == owner.id, UnreadItem.read_at.is_(None))
            .order_by(UnreadItem.created_at.desc(), UnreadItem.id)
            .offset(page * 8)
            .limit(8)
        )
    )
    rows = []
    for item in items:
        payload = vault.open_json(item.payload_cipher)
        title = payload.get("title", "изменение календаря")
        rows.append([{"text": title[:60], "callback_data": f"n:show:{item.id}"}])
    if total > 8:
        rows.append(
            [{"text": "дальше", "callback_data": f"n:list:{(page + 1) % ((total + 7) // 8)}"}]
        )
    rows.append([{"text": "закрыть список", "callback_data": "n:close:0"}])
    return {
        "text": f"<b>непросмотренные изменения · {total}</b>"
        if total
        else "непросмотренных изменений нет",
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": rows},
        "dismiss": action == "close",
    }


async def archive(pipe, timezone, day, cutoff):
    """Only called after the schedule with a working inbox entry has been delivered."""
    async with pipe.sessions.begin() as s:
        await lock_owner(s, pipe.settings.owner_telegram_id)
        rows = await s.scalars(
            select(UnreadItem)
            .where(
                UnreadItem.owner_id == pipe.settings.owner_telegram_id,
                UnreadItem.read_at.is_(None),
                UnreadItem.created_at <= cutoff,
            )
            .with_for_update()
        )
        for row in rows:
            if row.created_at.astimezone(ZoneInfo(timezone)).date().isoformat() < day:
                payload = pipe.vault.open_json(row.payload_cipher)
                if payload.get("archive_date") != day:
                    payload["archive_messages"] = list(payload.get("messages", {}))
                    payload["archive_date"] = day
                    row.payload_cipher = pipe.vault.seal_json(payload)
                    row.archived = True


async def cleanup(pipe):
    """Exact registered IDs only; old messages are folded, never falsely called deleted."""
    async with pipe.sessions() as s:
        rows = list(
            await s.scalars(
                select(UnreadItem).where(
                    UnreadItem.owner_id == pipe.settings.owner_telegram_id,
                    (UnreadItem.read_at.is_not(None) | UnreadItem.archived.is_(True)),
                )
            )
        )
    for row in rows:
        payload = pipe.vault.open_json(row.payload_cipher)
        for key, outcome in list(payload.get("messages", {}).items()):
            if not row.read_at and key not in payload.get("archive_messages", []):
                continue
            if outcome != "visible":
                continue
            try:
                await pipe.bot.delete_message(
                    chat_id=row.owner_id, message_id=int(key), request_timeout=10
                )
                outcome = "deleted"
            except TelegramBadRequest as exc:
                if "not found" in str(exc).lower():
                    outcome = "missing"
                else:
                    try:
                        await pipe.bot.edit_message_text(
                            chat_id=row.owner_id,
                            message_id=int(key),
                            text="просмотрено"
                            if row.read_at
                            else "изменение сохранено в списке у расписания",
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
                            request_timeout=10,
                        )
                        outcome = "folded"
                    except (TelegramBadRequest, TelegramForbiddenError):
                        outcome = "not_deletable"
            except TelegramForbiddenError:
                outcome = "forbidden"
            async with pipe.sessions.begin() as s:
                await lock_owner(s, row.owner_id)
                current = await s.get(UnreadItem, row.id, with_for_update=True)
                fresh = pipe.vault.open_json(current.payload_cipher)
                fresh.setdefault("messages", {})[key] = outcome
                current.payload_cipher = pipe.vault.seal_json(fresh)


async def register_view(session, identifier, message_id, vault):
    row = await session.get(UnreadItem, identifier, with_for_update=True)
    if row:
        payload = vault.open_json(row.payload_cipher)
        payload.setdefault("messages", {})[str(message_id)] = "visible"
        row.payload_cipher = vault.seal_json(payload)

        if row.kind == "created":
            req = await session.get(EventRequest, row.request_id)
            if req and req.status == "succeeded":
                from app.event_dialog import remember
                from app.event_queue import enqueue

                data = vault.open_json(req.payload_cipher)
                remember(data, message_id, "final", now().isoformat())
                data.setdefault("dialog", {})["final_message_id"] = message_id
                data["action_receipt"] = True
                req.payload_cipher = vault.seal_json(data)
                await enqueue(session, req, "cleanup")
