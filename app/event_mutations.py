"""Explicit edits/deletes of bot-created events, with durable operation identity and etags."""

import copy
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import select

from app.calendar_sync import projection, wake_sync
from app.db import CalendarMutation, UnreadItem, WriteOperation, now
from app.event_queue import enqueue, notice
from app.event_rules import NeedsField
from app.google import GoogleProblem
from app.mutation_rules import from_google, proposal_body, target_window, unchanged_for_move
from app.pending import other_unknown_write, release_dialog, write_lock
from app.schedule import wake_schedule


async def known_message(session, request, message_id, vault):
    if request.card_message_id == message_id:
        return True
    rows = await session.scalars(select(UnreadItem).where(UnreadItem.request_id == request.id))
    return any(
        str(message_id) in vault.open_json(row.payload_cipher).get("messages", {}) for row in rows
    )


async def callback(flow, session, owner, update, req, data, action):
    if action not in {
        "leave",
        "edit_created",
        "delete_created",
        "scope.one",
        "scope.all",
        "save_edit",
        "cancel_edit",
        "mutation_retry",
        "reload_edit",
    }:
        return False
    cb = update.callback_query
    operation = await session.get(WriteOperation, req.id)
    if not operation or operation.status != "succeeded":
        await notice(session, flow.vault, update.update_id, owner.id, "stale", cb.id)
        return True
    if action == "leave" and req.status == "succeeded":
        rows = await session.scalars(
            select(UnreadItem).where(UnreadItem.request_id == req.id, UnreadItem.read_at.is_(None))
        )
        for row in rows:
            row.read_at = now()
        await wake_sync(session, flow.settings)
        await wake_schedule(session, flow.settings)
        await notice(session, flow.vault, update.update_id, owner.id, "left", cb.id)
        return True
    allowed = False
    if action in ("edit_created", "delete_created") and req.status == "succeeded":
        data["edit"] = dict(action="edit" if action == "edit_created" else "delete", scope=None)
        req.status = "edit_loading"
        allowed = True
    elif action in ("scope.one", "scope.all") and req.status in ("edit_scope", "delete_scope"):
        data["edit"]["scope"] = action.split(".")[1]
        req.status = "edit_loading"
        allowed = True
    elif action == "save_edit" and req.status == "edit_proposal":
        req.status = "mutating"
        allowed = True
    elif (
        action == "cancel_edit"
        and req.status
        in (
            "awaiting",
            "conflict",
            "edit_proposal",
            "edit_conflict",
            "edit_scope",
            "delete_scope",
            "mutation_error",
        )
        and data.get("edit")
    ):
        if data.get("mutation_id"):
            existing = await session.get(CalendarMutation, data["mutation_id"])
            if existing and existing.status not in ("rejected", "done"):
                await notice(
                    session, flow.vault, update.update_id, owner.id, "write_in_progress", cb.id
                )
                return True
        data["edit"]["action"] = "cancel"
        req.status = "edit_loading"
        allowed = True
    elif action in ("mutation_retry", "reload_edit") and req.status in (
        "mutation_unknown",
        "mutation_error",
        "edit_conflict",
    ):
        if action == "reload_edit" and req.status == "mutation_unknown":
            await notice(
                session, flow.vault, update.update_id, owner.id, "write_in_progress", cb.id
            )
            return True
        if action == "mutation_retry" and data.get("mutation_id"):
            req.status = "mutating"
        else:
            data["edit"]["action"] = "edit"
            data.pop("mutation_id", None)
            req.status = "edit_loading"
        allowed = True
    if action == "reload_edit" and data.get("mutation_id"):
        existing = await session.get(CalendarMutation, data["mutation_id"])
        if existing and existing.status not in ("rejected", "done"):
            await notice(
                session, flow.vault, update.update_id, owner.id, "write_in_progress", cb.id
            )
            return True
    if not allowed:
        await notice(session, flow.vault, update.update_id, owner.id, "stale", cb.id)
        return True
    req.revision += 1
    data.update(callback_id=cb.id, flow_version=2, edit_mode="created", patch_calls=0)
    data.pop("ready", None)
    data.pop("write_authorized_revision", None)
    if action == "save_edit":
        edit = data["edit"]
        mutation = CalendarMutation(
            id=uuid4().hex,
            request_id=req.id,
            revision=req.revision,
            kind="edit",
            payload_cipher=flow.vault.seal_json(
                dict(
                    target=edit["target"],
                    base=edit["base"],
                    patch=edit["patch"],
                    destination=edit["destination"],
                    resolved=edit["resolved"],
                    calendar_title=edit["calendar_title"],
                    stage="prepared",
                )
            ),
        )
        session.add(mutation)
        data["mutation_id"] = mutation.id
    owner.active_request_id = req.id
    await flow.changed(session, req, data)
    await enqueue(session, req, "mutation")
    return True


class Mutations:
    def __init__(self, pipe):
        self.pipe = pipe

    async def current(self, target):
        response = await self.pipe.events.request(
            "GET", target["google_id"], target["account"], target["id"]
        )
        if response.status_code in (404, 410):
            return None
        if response.status_code != 200:
            raise GoogleProblem("check_failed")
        body = response.json()
        return body if body.get("status") != "cancelled" else None

    async def __call__(self, job):
        req, data = await self.pipe.snapshot(job)
        if req is None:
            return False
        try:
            if req.status == "edit_loading":
                return await self.load(job, req, data)
            if req.status == "edit_checking":
                return await self.propose(job, req, data)
            if req.status == "mutating":
                async with self.pipe.sessions.begin() as session:
                    if not await write_lock(session, req.owner_id) or await other_unknown_write(
                        session, req
                    ):
                        return now() + timedelta(seconds=3)
                    return await self.write(job, req, data)
        except (GoogleProblem, NeedsField, ValueError, KeyError) as exc:
            if job.attempts < 3 and getattr(exc, "kind", "") in (
                "temporary_error",
                "check_failed",
                "write_uncertain",
            ):
                return True
            status = "mutation_unknown" if data.get("mutation_id") else "mutation_error"
            await self.pipe.transition(
                job, status, mutation_error=getattr(exc, "kind", "check_failed")
            )
        return False

    async def load(self, job, req, data):
        p = self.pipe
        async with p.sessions() as session:
            operation = await session.get(WriteOperation, req.id)
            original = p.vault.open_json(operation.payload_cipher)
        target = copy.deepcopy(
            data.get("created_target")
            or dict(
                google_id=original["google_id"], account=original["account"], id=operation.event_id
            )
        )
        account, calendars = await p.events.fresh_calendars(target["account"])
        source = next(
            (c for c in p.events.writable(calendars) if c["google_id"] == target["google_id"]), None
        )
        if source is None or account != target["account"]:
            raise GoogleProblem("no_writable_calendar")
        edit = copy.deepcopy(data["edit"])
        if edit.get("scope") == "all" and target.get("parent_id"):
            target["id"] = target["parent_id"]
        raw = await self.current(target)
        if raw is None:
            return await self.deleted(job, req, data)
        if (
            (raw.get("recurrence") or raw.get("recurringEventId"))
            and not edit.get("scope")
            and edit["action"] != "cancel"
        ):
            await p.transition(
                job, "edit_scope" if edit["action"] == "edit" else "delete_scope", edit=edit
            )
            return False
        if edit.get("scope") == "one" and raw.get("recurrence"):
            left, right = target_window(raw)
            response = await p.events.request(
                "GET",
                target["google_id"],
                target["account"],
                target["id"],
                instances=True,
                params=dict(timeMin=left, timeMax=right, showDeleted="false", maxResults="10"),
            )
            if response.status_code != 200:
                raise GoogleProblem("check_failed")
            rows = response.json().get("items", [])
            matched = [
                x
                for x in rows
                if x.get("originalStartTime", {}).get("dateTime")
                and datetime.fromisoformat(x["originalStartTime"]["dateTime"])
                == datetime.fromisoformat(raw["start"]["dateTime"])
            ]
            if len(matched) != 1:
                raise GoogleProblem("instance_missing")
            target.update(parent_id=target["id"], id=matched[0]["id"])
            raw = matched[0]
        if not raw.get("etag") or not raw.get("start", {}).get("dateTime"):
            raise GoogleProblem("unsupported_event")
        parsed = from_google(raw, data["parsed"], source["id"], data["timezone_snapshot"])
        edit.update(target=target, base=raw, base_parsed=parsed)

        async def save(session, row, payload):
            payload.update(
                edit=edit,
                parsed=parsed,
                account=account,
                calendars=[
                    dict(id=c["id"], title=c["title"]) for c in p.events.writable(calendars)
                ],
            )
            payload.pop("mutation_id", None)
            payload.pop("approved_conflicts", None)
            if edit["action"] == "delete":
                mutation = CalendarMutation(
                    id=uuid4().hex,
                    request_id=row.id,
                    revision=row.revision,
                    kind="delete",
                    payload_cipher=p.vault.seal_json(
                        dict(target=target, base=raw, stage="prepared")
                    ),
                )
                session.add(mutation)
                payload["mutation_id"] = mutation.id
                row.status = "mutating"
            elif edit["action"] == "cancel":
                row.status = "succeeded"
                payload.update(
                    result=dict(id=raw["id"], htmlLink=raw.get("htmlLink")),
                    result_heading="изменения отменены, слот сохранён",
                    created_target=target,
                )
                payload["resolved"] = self.raw_draft(raw, parsed)
                payload["calendar_title"] = source["title"]
                payload.pop("edit_mode", None)
                await release_dialog(session, row)
            else:
                row.status, row.awaiting_field = "awaiting", "created_edit"
                payload.update(reason="created_edit", edit_mode="created")
            row.card_version += 1
            await enqueue(session, row, "card")

        await p.mutate(job, save)
        return edit["action"] == "delete"

    @staticmethod
    def raw_draft(raw, parsed):
        return dict(
            summary=raw.get("summary", ""),
            start=raw["start"]["dateTime"],
            end=raw["end"]["dateTime"],
            timezone=parsed["timezone"],
            calendar_id=parsed["calendar_id"],
            duration_source="explicit",
            location=raw.get("location", ""),
            description=raw.get("description", ""),
            recurrence=raw.get("recurrence"),
        )

    async def propose(self, job, req, data):
        p, edit = self.pipe, copy.deepcopy(data["edit"])
        account, calendars = await p.events.fresh_calendars(edit["target"]["account"])
        writable = p.events.writable(calendars)
        selected = next((c for c in writable if c["id"] == data["parsed"]["calendar_id"]), None)
        if not selected:
            await p.transition(
                job,
                "awaiting",
                awaiting_field="calendar",
                reason="calendar_unavailable",
                calendars=[dict(id=c["id"], title=c["title"]) for c in writable],
            )
            return False
        current = await self.current(edit["target"])
        if current is None or current.get("etag") != edit["base"].get("etag"):
            await p.transition(job, "edit_conflict", mutation_error="external_change")
            return False
        try:
            draft, proposed, patch = proposal_body(
                req.id, edit["base"], data["parsed"], data["patch_fields"], data, writable
            )
        except NeedsField as exc:
            await p.transition(job, "awaiting", awaiting_field=exc.field, reason=exc.reason)
            return False
        edit.update(
            resolved=draft,
            proposed=proposed,
            patch=patch,
            destination=selected["google_id"],
            calendar_title=selected["title"],
        )
        if not await self.check_conflicts(job, data, edit, calendars):
            return False
        await p.transition(job, "edit_proposal", edit=edit)
        return False

    async def save_operation(self, job, identifier, status, payload):
        async def save(session, row, data):
            operation = await session.get(CalendarMutation, identifier)
            operation.status = status
            operation.payload_cipher = self.pipe.vault.seal_json(payload)
            operation.updated_at = now()

        return await self.pipe.mutate(job, save)

    async def rejected(self, job, operation, payload, reason="external_change"):
        if await self.save_operation(job, operation.id, "rejected", payload):
            await self.pipe.transition(
                job, "edit_conflict", mutation_error=reason, created_target=payload["target"]
            )
        return False

    async def check_conflicts(self, job, data, edit, calendars):
        draft = edit["resolved"]
        conflicts = await self.pipe.events.conflicts(
            calendars,
            draft["start"],
            draft.get("busy_until", draft["end"]),
            edit["target"]["account"],
            exclude=edit["target"]["id"],
            intervals=draft.get("intervals"),
        )
        keys = [c["key"] for c in conflicts]
        if set(keys) - set(data.get("approved_conflicts", [])):
            await self.pipe.transition(
                job,
                "conflict",
                conflicts=conflicts,
                conflict_keys=keys,
                resolved=draft,
                conflict_page=0,
                edit_mode="created",
                edit=edit,
            )
            return False
        return True

    async def write(self, job, req, data):
        p = self.pipe
        async with p.sessions() as session:
            op = await session.get(CalendarMutation, data["mutation_id"])
            payload = p.vault.open_json(op.payload_cipher)
        target = payload["target"]
        if (
            p.settings.event_write_mode == "off"
            or p.settings.event_write_mode != data["write_mode"]
        ):
            return await self.rejected(job, op, payload, "disabled")
        current = await self.current(target)
        if op.kind == "delete":
            if current is None:
                return await self.complete(job, op, payload, None)
            if current.get("etag") != payload["base"]["etag"]:
                return await self.rejected(job, op, payload)
        else:
            # A committed marker is conclusive even if the PATCH response was lost.
            if (
                current
                and current.get("extendedProperties", {}).get("private", {}).get("lesha_mutation")
                == op.id
            ):
                return await self.complete(job, op, payload, current)
            destination = payload["destination"]
            if destination != target["google_id"]:
                moved_target = dict(target, google_id=destination)
                moved = await self.current(moved_target)
                if payload["stage"] == "moving":
                    if moved and current is None:
                        if not unchanged_for_move(payload["base"], moved):
                            # The move happened; preserve subsequent external edits.
                            payload.update(target=moved_target, base=moved)
                            return await self.rejected(job, op, payload, "moved_external_change")
                        payload.setdefault("echoes", []).append(
                            dict(calendar=target["google_id"], id=target["id"], value=None)
                        )
                        payload.update(target=moved_target, base=moved, stage="moved")
                        if not await self.save_operation(job, op.id, "prepared", payload):
                            return False
                        target, current = moved_target, moved
                    elif moved or current is None:
                        raise GoogleProblem("write_uncertain")
                if target["google_id"] != destination:
                    if moved or current is None or current.get("etag") != payload["base"]["etag"]:
                        return await self.rejected(job, op, payload)
            elif current is None or current.get("etag") != payload["base"]["etag"]:
                return await self.rejected(job, op, payload)
        account, calendars = await p.events.fresh_calendars(target["account"])
        writable = p.events.writable(calendars)
        required = {target["google_id"]} | (
            {payload["destination"]} if op.kind != "delete" else set()
        )
        if account != target["account"] or not required <= {c["google_id"] for c in writable}:
            return await self.rejected(job, op, payload, "calendar_unavailable")
        if op.kind != "delete":
            edit = dict(data["edit"], target=target, resolved=payload["resolved"])
            if not await self.check_conflicts(job, data, edit, calendars):
                # No write attempted: a new explicit preview can replace this rejected intent.
                await self.save_operation(job, op.id, "rejected", payload)
                return False
            if target["google_id"] != payload["destination"]:
                payload["stage"] = "moving"
                if not await self.save_operation(job, op.id, "sending", payload):
                    return False
                response = await p.events.request(
                    "POST",
                    target["google_id"],
                    account,
                    target["id"],
                    move=True,
                    params=dict(destination=payload["destination"], sendUpdates="none"),
                    headers={"If-Match": current["etag"]},
                )
                if response.status_code in (400, 403, 404, 412):
                    return await self.rejected(job, op, payload, "move_rejected")
                if response.status_code != 200:
                    raise GoogleProblem("write_uncertain")
                moved = response.json()
                old_target = dict(target)
                target = dict(target, google_id=payload["destination"], id=moved["id"])
                payload.update(target=target, base=moved, stage="moved")
                payload.setdefault("echoes", []).append(
                    dict(calendar=old_target["google_id"], id=old_target["id"], value=None)
                )
                if not await self.save_operation(job, op.id, "prepared", payload):
                    return False
                if not unchanged_for_move(current, moved):
                    return await self.rejected(job, op, payload, "moved_external_change")
                current = moved
        payload["stage"] = "deleting" if op.kind == "delete" else "patching"
        if not await self.save_operation(job, op.id, "sending", payload):
            return False
        if op.kind == "delete":
            response = await p.events.request(
                "DELETE",
                target["google_id"],
                account,
                target["id"],
                params={"sendUpdates": "none"},
                headers={"If-Match": current["etag"]},
            )
            if response.status_code in (204, 404, 410):
                return await self.complete(job, op, payload, None)
        else:
            patch = copy.deepcopy(payload["patch"])
            private = dict(
                current.get("extendedProperties", {}).get("private", {}), lesha_mutation=op.id
            )
            patch["extendedProperties"] = dict(
                current.get("extendedProperties", {}), private=private
            )
            response = await p.events.request(
                "PATCH",
                target["google_id"],
                account,
                target["id"],
                json=patch,
                params={"sendUpdates": "none"},
                headers={"If-Match": current["etag"]},
            )
            if response.status_code == 200:
                return await self.complete(job, op, payload, response.json())
        if response.status_code in (400, 403, 404, 412):
            return await self.rejected(job, op, payload)
        raise GoogleProblem("write_uncertain")

    async def complete(self, job, op, payload, raw):
        p = self.pipe
        target = payload["target"]
        payload.setdefault("echoes", []).append(
            dict(
                calendar=target["google_id"],
                id=target["id"],
                value=projection(raw) if raw else None,
            )
        )

        async def save(session, row, data):
            operation = await session.get(CalendarMutation, op.id)
            operation.status = "done"
            operation.payload_cipher = p.vault.seal_json(payload)
            data.update(created_target=target, action_receipt=bool(raw))
            data.pop("edit_mode", None)
            data.pop("mutation_id", None)
            if raw:
                data["parsed"] = from_google(
                    raw,
                    data["parsed"],
                    payload["resolved"]["calendar_id"],
                    data["timezone_snapshot"],
                )
                data["resolved"] = self.raw_draft(raw, data["parsed"])
                data.update(
                    result=dict(id=raw["id"], htmlLink=raw.get("htmlLink")),
                    calendar_title=payload["calendar_title"],
                    result_heading="слот изменён",
                )
                row.status = "succeeded"
            else:
                row.status = "deleted"
                for item in await session.scalars(
                    select(UnreadItem).where(
                        UnreadItem.request_id == row.id, UnreadItem.read_at.is_(None)
                    )
                ):
                    item.read_at = now()
            await release_dialog(session, row)
            await wake_schedule(session, p.settings)
            await wake_sync(session, p.settings)
            row.card_version += 1
            await enqueue(session, row, "card")

        await p.mutate(job, save)
        return False

    async def deleted(self, job, req, data):
        async def save(session, row, payload):
            row.status = "deleted"
            payload.update(action_receipt=False)
            payload.pop("edit_mode", None)
            await release_dialog(session, row)
            for item in await session.scalars(
                select(UnreadItem).where(UnreadItem.request_id == row.id)
            ):
                item.read_at = now()
            await wake_schedule(session, self.pipe.settings)
            await wake_sync(session, self.pipe.settings)
            row.card_version += 1
            await enqueue(session, row, "card")

        await self.pipe.mutate(job, save)
        return False
