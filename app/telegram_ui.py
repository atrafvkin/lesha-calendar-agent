import asyncio
import json
import logging
import math
from datetime import timedelta
from pathlib import Path

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions, Message, Update
from sqlalchemy import func, select

from app.calendar_sync import wake_sync
from app.db import (
    Calendar,
    EventJob,
    OAuthState,
    ScheduleState,
    TelegramUpdate,
    ensure_owner,
    lock_owner,
    now,
)
from app.google import GoogleProblem
from app.rules import Section, UserRules
from app.schedule import wake_schedule
from app.security import authorized
from app.time_display import timezone_label

logger = logging.getLogger("lesha")


async def newer_edit(session, owner, message_id, update_id):
    return await session.scalar(
        select(TelegramUpdate.update_id)
        .where(
            TelegramUpdate.owner_id == owner,
            TelegramUpdate.sent_message_id == message_id,
            TelegramUpdate.update_id > update_id,
            TelegramUpdate.created_at > now() - timedelta(days=1),
        )
        .limit(1)
    )


TEXT = json.loads(Path(__file__).with_name("messages.json").read_text())
LABEL = TEXT["labels"]


def button(label, data):
    return {"text": label, "callback_data": data}


def task_message_matches(message, markup, text, message_id):
    # API responses attach a bot to nested aiogram objects. Compare their public wire fields.
    return (
        isinstance(message, Message)
        and message.message_id == message_id
        and message.text == text
        and message.reply_markup is not None
        and message.reply_markup.model_dump(exclude_none=True)
        == markup.model_dump(exclude_none=True)
    )


def nav(back="menu"):
    return [button(LABEL["back"], back), button(LABEL["menu"], "menu")]


def menu():
    return [[button(LABEL[k], k)] for k in ("google", "calendars", "tasks", "timezone", "status")]


def view(text, rows=None):
    return {"text": text, "reply_markup": {"inline_keyboard": rows or [nav()]}}


class TelegramUI:
    def __init__(self, settings, sessions, google, vault, bot):
        self.settings, self.sessions, self.google = settings, sessions, google
        self.vault, self.bot = vault, bot

    async def handle(self, update: Update):
        if not authorized(update, self.settings.owner_telegram_id):
            return
        cb = update.callback_query
        data = (cb.data or "") if cb else ""
        tasks = data == "tasks" or data.startswith("tasks:")
        catalogue = None
        acknowledged = False
        if tasks:
            from app.task_menu import load

            try:
                async with asyncio.timeout(2):
                    await self.bot.answer_callback_query(cb.id, cache_time=0, request_timeout=2)
                acknowledged = True
            except (TelegramAPIError, TimeoutError, OSError) as exc:
                logger.warning(
                    "tasks callback ack failed update=%d kind=%s",
                    update.update_id,
                    type(exc).__name__,
                )
            async with self.sessions() as session:
                recorded = await session.get(TelegramUpdate, update.update_id)
            if recorded:
                await self.deliver(update.update_id)
                return
            catalogue = await load(self, data)
        # The desired preference and its keyboard are committed together before the edit.
        async with self.sessions.begin() as session:
            await lock_owner(session, self.settings.owner_telegram_id)
            owner = await ensure_owner(session, self.settings.owner_telegram_id)
            saved = await session.get(TelegramUpdate, update.update_id)
            if saved is None:
                if tasks:
                    from app.task_menu import render

                    if await newer_edit(session, owner.id, cb.message.message_id, update.update_id):
                        session.add(
                            TelegramUpdate(
                                update_id=update.update_id,
                                owner_id=owner.id,
                                status="completed",
                                completed_at=now(),
                                response_cipher=self.vault.seal_json(
                                    {
                                        "superseded": True,
                                        "task_action": data.split(":")[1]
                                        if ":" in data
                                        else "open",
                                        "task_ack": acknowledged,
                                        "task_edit": "superseded",
                                    }
                                ),
                            )
                        )
                        return
                    owner.edit_calendar_id = owner.edit_expires_at = None
                    response = await render(session, self, data, catalogue, cb.message.message_id)
                    response["task_action"] = data.split(":")[1] if ":" in data else "open"
                    response["task_ack"] = acknowledged
                else:
                    response = await self.render(session, owner, update)
                response["chat_id"] = owner.id
                response["edit_message_id"] = cb.message.message_id if cb else None
                if cb and (cb.data or "").startswith("n:"):
                    state = await session.get(ScheduleState, owner.id)
                    schedule = self.vault.open_json(state.payload_cipher) if state else {}
                    if cb.message.message_id == schedule.get("message_id"):
                        response["edit_message_id"] = None
                    elif (cb.data or "").startswith("n:show:"):
                        from app.db import UnreadItem

                        item = await session.get(UnreadItem, cb.data.split(":")[2])
                        payload = self.vault.open_json(item.payload_cipher) if item else {}
                        if str(cb.message.message_id) not in payload.get("messages", {}):
                            response["edit_message_id"] = None
                response["callback_id"] = cb.id if cb and not acknowledged else None
                saved = TelegramUpdate(
                    update_id=update.update_id,
                    owner_id=owner.id,
                    status="prepared",
                    sent_message_id=response["edit_message_id"],
                    response_cipher=self.vault.seal_json(response),
                )
                session.add(saved)
        await self.deliver(update.update_id)

    async def deliver(self, update_id):
        # Only the caller that durably claimed a new send can issue it.
        while True:
            async with self.sessions.begin() as session:
                saved = await session.get(TelegramUpdate, update_id, with_for_update=True)
                if saved.status in ("completed", "uncertain"):
                    return
                response = self.vault.open_json(saved.response_cipher)
                sending = not response.get("edit_message_id") and not response.get("dismiss")
                if sending:
                    if saved.status == "sending":
                        saved.status = "uncertain"
                        return
                    saved.status = "sending"
            try:
                if not await self.deliver_locked(update_id, sending):
                    return
            except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
                async with self.sessions.begin() as session:
                    saved = await session.get(TelegramUpdate, update_id, with_for_update=True)
                    if sending and saved.status == "sending":
                        saved.status = "prepared"
                raise
            except (TelegramNetworkError, TelegramServerError, TimeoutError, OSError):
                # Retrying an edit is safe even if Telegram applied it before the connection broke.
                if sending or not response.get("task_action"):
                    raise
                async with self.sessions.begin() as session:
                    saved = await session.get(TelegramUpdate, update_id, with_for_update=True)
                    current = self.vault.open_json(saved.response_cipher)
                    if saved.status != "prepared" or current.get("task_recovery"):
                        return
                    repeated = current.get("task_edit") == "network_retry"
                    if repeated:
                        self.prepare_task_recovery(saved, current, "network_unconfirmed")
                    else:
                        current["task_edit"] = "network_retry"
                        saved.response_cipher = self.vault.seal_json(current)
                if not repeated:
                    raise

    def prepare_task_recovery(self, saved, response, reason):
        # Offer a fresh read. Never resend a possibly stale checkbox or repeat the selection.
        response["task_recovery"] = response["edit_message_id"]
        response["edit_message_id"] = response["callback_id"] = None
        response["task_edit"] = reason
        response["task_keyboard_confirmed"] = False
        response.update(view(TEXT["task_recover"], [[button(LABEL["tasks_refresh"], "tasks")]]))
        saved.response_cipher = self.vault.seal_json(response)
        saved.status = "prepared"

    async def deliver_locked(self, update_id, sending):
        async with self.sessions.begin() as session:
            saved = await session.get(TelegramUpdate, update_id, with_for_update=True)
            if saved.status == "completed":
                return
            response = self.vault.open_json(saved.response_cipher)
            message_id = response.get("edit_message_id")
            source = message_id or response.get("task_recovery")
            if response.get("task_recovery") and not sending:
                return True
            if source:
                await session.execute(select(func.pg_advisory_xact_lock(109486, source)))
                if await newer_edit(session, saved.owner_id, source, update_id):
                    saved.status, saved.completed_at = "completed", now()
                    if response.get("task_action"):
                        response["task_edit"] = "superseded"
                        saved.response_cipher = self.vault.seal_json(response)
                    return
            if response["callback_id"]:
                try:
                    await self.bot.answer_callback_query(response["callback_id"], request_timeout=2)
                except (TelegramAPIError, TimeoutError, OSError):
                    pass
            markup = InlineKeyboardMarkup.model_validate(response["reply_markup"])
            kwargs = dict(
                chat_id=response["chat_id"],
                text=response["text"],
                reply_markup=markup,
                parse_mode=response.get("parse_mode"),
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            if response.get("dismiss"):
                if message_id:
                    try:
                        await self.bot.delete_message(
                            chat_id=response["chat_id"], message_id=message_id
                        )
                    except TelegramBadRequest as exc:
                        if "not found" not in str(exc).lower():
                            await self.bot.edit_message_text(
                                chat_id=response["chat_id"],
                                message_id=message_id,
                                text="закрыто",
                                reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
                            )
            elif message_id:
                try:
                    edited = await self.bot.edit_message_text(message_id=message_id, **kwargs)
                    if response.get("task_action"):
                        matches = task_message_matches(edited, markup, kwargs["text"], message_id)
                        if not matches:
                            self.prepare_task_recovery(saved, response, "edit_mismatch")
                            return True
                        response["task_edit"] = "edited"
                        response["task_keyboard_confirmed"] = True
                except TelegramBadRequest as exc:
                    error = exc.message.lower()
                    if "message is not modified" in error:
                        if response.get("task_action"):
                            response["task_edit"] = "already_current"
                            response["task_keyboard_confirmed"] = True
                    elif response.get("task_action") and any(
                        reason in error
                        for reason in (
                            "message to edit not found",
                            "message can't be edited",
                            "message can not be edited",
                            "message_id_invalid",
                        )
                    ):
                        self.prepare_task_recovery(saved, response, "uneditable")
                        return True
                    else:
                        raise
            else:
                message_id = (await self.bot.send_message(**kwargs)).message_id
                if response.get("task_recovery"):
                    response["recovery_message_id"] = message_id
            saved.sent_message_id = source or message_id
            if response.get("unread_id") and message_id:
                from app.unread import register_view

                await register_view(session, response["unread_id"], message_id, self.vault)
            saved.status, saved.completed_at = "completed", now()
            if response.get("task_action"):
                saved.response_cipher = self.vault.seal_json(response)
                logger.info(
                    "tasks menu delivered update=%d action=%s early_ack=%s edit=%s",
                    update_id,
                    response["task_action"],
                    response["task_ack"],
                    response.get("task_edit"),
                )

    async def calendar(self, session, owner, identifier):
        try:
            cal_id = int(identifier)
        except ValueError:
            return None
        cal = await session.get(Calendar, cal_id)
        if not cal or cal.owner_id != owner.id or not cal.available:
            return None
        return cal

    async def render(self, session, owner, update):
        cb = update.callback_query
        data = cb.data if cb else None
        message = update.message
        text = message.text if message else ""
        if text and text.split()[0].split("@")[0] in ("/start", "/menu"):
            data = "menu"
        if data:
            owner.edit_calendar_id = None
            owner.edit_expires_at = None
        if self.settings.pending_enabled and (
            text == "/requests" or data and data.startswith("p:")
        ):
            from app.pending_ui import render

            return await render(session, owner, data or "p:list:0", self.vault, self.settings)
        if data and data.startswith("n:"):
            from app.unread import render

            return await render(session, owner, data, self.vault, self.settings)
        if data == "menu":
            rows = menu()
            rows.append([button("время расписания и задач", "times")])
            if self.settings.pending_enabled:
                rows.append([button("мои заявки", "p:list:0")])
            return view(TEXT["menu"].format(name=self.settings.bot_name.lower()), rows)
        words = text.split()
        clock_commands = {"/morning": "morning_time", "/rollover": "rollover_time"}
        cmd = words[0].split("@")[0] if words else ""
        if data == "times" or cmd in clock_commands:
            if cmd in clock_commands:
                from datetime import time

                try:
                    clock = time.fromisoformat(words[1])
                    if len(words) != 2 or clock.strftime("%H:%M") != words[1]:
                        raise ValueError
                except (IndexError, ValueError):
                    return view("введи время в формате чч:мм", [nav("times")])
                setattr(owner, clock_commands[cmd], words[1])
                await wake_schedule(session, self.settings)
            return view(
                f"утреннее расписание: {owner.morning_time}\n"
                f"ночной перенос: {owner.rollover_time}\n"
                "для изменения отправь /morning чч:мм или /rollover чч:мм",
                [nav()],
            )
        if data == "google":
            try:
                url = await self.google.authorization_url(session)
            except GoogleProblem as exc:
                return view(TEXT["google_errors"][exc.kind])
            return view(TEXT["google_link"], [[{"text": LABEL["authorize"], "url": url}], nav()])
        if data == "status":
            conn = await self.google.connection(session)
            state = conn.status if self.settings.google_configured else "not_configured"
            if state == "pending":
                active = await session.scalar(
                    select(OAuthState.state_hash)
                    .where(
                        OAuthState.owner_id == owner.id,
                        OAuthState.purpose == "calendar",
                        OAuthState.consumed_at.is_(None),
                        OAuthState.expires_at > now(),
                    )
                    .limit(1)
                )
                if not active:
                    state = "reauthorize"
            result = TEXT["status"].format(
                google=TEXT["google_states"][state],
                timezone=timezone_label(owner.timezone),
                duration=owner.default_duration_minutes,
                morning=owner.morning_time,
                schedule=LABEL["yes" if self.settings.schedule_enabled else "no"],
                url=LABEL["yes" if self.settings.url_enabled else "no"],
                pdf=LABEL["yes" if self.settings.pdf_enabled else "no"],
                notifications=LABEL["yes" if self.settings.change_notifications_enabled else "no"],
                sync=LABEL["yes" if self.settings.calendar_sync_enabled else "no"],
                event_mode=TEXT["event_modes"][self.settings.event_write_mode],
                recurring=LABEL[
                    "yes"
                    if self.settings.recurring_enabled and self.settings.event_write_mode != "off"
                    else "no"
                ],
                image=LABEL[
                    "yes"
                    if self.settings.image_enabled and self.settings.event_write_mode != "off"
                    else "no"
                ],
                voice=LABEL[
                    "yes"
                    if self.settings.voice_enabled and self.settings.event_write_mode != "off"
                    else "no"
                ],
            )
            if self.settings.schedule_enabled:
                saved = await session.get(ScheduleState, owner.id)
                snapshot = self.vault.open_json(saved.payload_cipher) if saved else {}
                delivery = snapshot.get("delivery")
                key = (
                    "uncertain"
                    if delivery in ("sending", "uncertain")
                    else "partial"
                    if snapshot.get("unavailable")
                    else "delivered"
                    if delivery == "delivered"
                    else "pending"
                )
                result += "\n" + TEXT["schedule_delivery"][key]
            if self.settings.change_notifications_enabled:
                sync_job = await session.get(EventJob, "calendar_sync:owner")
                sync_state = (
                    self.vault.open_json(sync_job.payload_cipher)
                    if sync_job and sync_job.payload_cipher
                    else {}
                )
                if sync_state.get("delivery") in ("sending", "uncertain"):
                    result += "\n" + TEXT["changes_uncertain"]
                elif any(c.get("error") for c in sync_state.get("calendars", {}).values()):
                    result += "\n" + TEXT["changes_partial"]
            if self.settings.google_consent_mode == "testing":
                result += TEXT["status_testing"]
            elif self.settings.google_consent_mode != "production":
                result += TEXT["status_unknown"]
            return view(result)
        if data == "timezone":
            return view(
                TEXT["timezone"].format(timezone=timezone_label(owner.timezone)),
                [[button(city, "tz:" + zone)] for zone, city in TEXT["timezones"].items()]
                + [nav()],
            )
        if data and data.startswith("tz:"):
            zone = data[3:]
            if zone not in TEXT["timezones"]:
                return view(TEXT["invalid_button"])
            owner.timezone = UserRules(timezone=zone).timezone
            await wake_schedule(session, self.settings)
            await wake_sync(session, self.settings)
            return view(
                TEXT["timezone_saved"].format(timezone=timezone_label(zone)), [nav("timezone")]
            )
        if data and (data == "calendars" or data == "refresh" or data.startswith("page:")):
            if data in ("calendars", "refresh"):
                try:
                    await self.google.sync(session)
                except GoogleProblem as exc:
                    return view(
                        TEXT["google_errors"].get(
                            exc.kind, TEXT["google_errors"]["temporary_error"]
                        ),
                        [[button(LABEL["google"], "google")], nav()],
                    )
            page = int(data[5:]) if data.startswith("page:") and data[5:].isdigit() else 0
            return await self.calendar_list(session, owner, page)
        if data and data.startswith("default:"):
            cal = await self.calendar(session, owner, data[8:])
            conn = await self.google.connection(session)
            if (
                not cal
                or cal.account_id != conn.account_calendar_id
                or cal.access_role not in ("writer", "owner")
            ):
                return view(TEXT["unavailable"])
            owner.default_calendar_id = cal.id
            if cal.section == "unconfigured":
                cal.section, cal.busy = "mine", True
            await wake_schedule(session, self.settings)
            return self.calendar_card(cal, owner.default_calendar_id)
        if data and data.startswith("cal:"):
            cal = await self.calendar(session, owner, data[4:])
            return (
                self.calendar_card(cal, owner.default_calendar_id)
                if cal
                else view(TEXT["unavailable"])
            )
        if data and data.startswith(("section:", "busy:", "notify:", "purpose:")):
            parts = data.split(":")
            cal = await self.calendar(session, owner, parts[1])
            if not cal:
                return view(TEXT["unavailable"])
            if parts[0] == "section" and len(parts) == 3 and parts[2] in Section:
                cal.section = parts[2]
                # Section assignment supplies defaults; the busy toggle remains independent.
                cal.busy = cal.section == "mine"
            elif parts[0] in ("busy", "notify") and len(parts) == 3 and parts[2] in ("0", "1"):
                setattr(cal, "busy" if parts[0] == "busy" else "notify_changes", parts[2] == "1")
            elif parts[0] == "purpose":
                owner.edit_calendar_id = cal.id
                owner.edit_expires_at = now() + timedelta(minutes=15)
                return view(TEXT["purpose_prompt"], [nav("cal:" + str(cal.id))])
            else:
                return view(TEXT["invalid_button"])
            await wake_schedule(session, self.settings)
            await wake_sync(session, self.settings)
            return self.calendar_card(cal, owner.default_calendar_id)
        if not data and owner.edit_calendar_id and owner.edit_expires_at > now():
            cal = await self.calendar(session, owner, str(owner.edit_calendar_id))
            if not cal:
                owner.edit_calendar_id = None
                return view(TEXT["unavailable"])
            if not text or not text.strip() or len(text.strip()) > 300:
                return view(TEXT["purpose_invalid"], [nav("cal:" + str(cal.id))])
            cal.purpose = "" if text.strip() == "-" else text.strip()
            owner.edit_calendar_id, owner.edit_expires_at = None, None
            return self.calendar_card(cal, owner.default_calendar_id)
        return view(TEXT["invalid_button"] if data else TEXT["future"])

    def section_labels(self):
        return {**TEXT["sections"], "olya": self.settings.profile.other_section}

    async def calendar_list(self, session, owner, page=0):
        calendars = (
            await session.scalars(
                select(Calendar)
                .where(Calendar.owner_id == owner.id, Calendar.available.is_(True))
                .order_by(Calendar.id)
            )
        ).all()
        pages = max(1, math.ceil(len(calendars) / 8))
        page = max(0, min(page, pages - 1))
        rows = [
            [button(f"{c.title[:40]} · {self.section_labels()[c.section]}", f"cal:{c.id}")]
            for c in calendars[page * 8 : (page + 1) * 8]
        ]
        paging = []
        if page:
            paging.append(button(LABEL["previous"], f"page:{page - 1}"))
        if page + 1 < pages:
            paging.append(button(LABEL["next"], f"page:{page + 1}"))
        if paging:
            rows.append(paging)
        rows += [[button(LABEL["refresh"], "refresh")], nav()]
        return view(
            (
                TEXT["calendars"].format(page=page + 1, pages=pages)
                + (
                    "\nвыбери персональный календарь и нажми «выбрать по умолчанию»."
                    if owner.default_calendar_id is None
                    else ""
                )
            )
            if calendars
            else TEXT["empty"],
            rows,
        )

    def calendar_card(self, cal, default_id=None):
        rows = [
            [button(label, f"section:{cal.id}:{section}")]
            for section, label in self.section_labels().items()
            if section != "unconfigured"
        ]
        if cal.access_role in ("owner", "writer"):
            rows.append(
                [
                    button(
                        "✓ по умолчанию" if default_id == cal.id else "выбрать по умолчанию",
                        f"default:{cal.id}",
                    )
                ]
            )
        rows += [
            [
                button(
                    LABEL["busy"] + ": " + LABEL["yes" if cal.busy else "no"],
                    f"busy:{cal.id}:{int(not cal.busy)}",
                )
            ],
            [
                button(
                    LABEL["notify"] + ": " + LABEL["yes" if cal.notify_changes else "no"],
                    f"notify:{cal.id}:{int(not cal.notify_changes)}",
                )
            ],
            [button(LABEL["purpose"], f"purpose:{cal.id}")],
            nav("page:0"),
        ]
        return view(
            TEXT["calendar"].format(
                title=cal.title[:500],
                role=TEXT["roles"].get(cal.access_role, cal.access_role),
                section=self.section_labels()[cal.section],
                busy=LABEL["yes" if cal.busy else "no"],
                notify=LABEL["yes" if cal.notify_changes else "no"],
                purpose=cal.purpose or LABEL["unset"],
            ),
            rows,
        )
