"""Bounded live incremental API check; only one durable marked test event, no user updates."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

from app.calendar_sync import CalendarSync, projection, render_changes
from app.config import Settings
from app.db import Calendar, ScheduleState, lock_owner, make_database, now
from app.google import GoogleService
from app.google_events import TEST_TITLE, GoogleEvents
from app.security import Vault


async def main():
    settings = Settings()
    engine, sessions = make_database(settings.sql_url)
    vault = Vault(settings.token_encryption_key.get_secret_value())
    api = GoogleEvents(settings, sessions, GoogleService(settings, vault), vault)
    handler = CalendarSync(SimpleNamespace(events=api))
    try:
        async with sessions.begin() as s:
            await lock_owner(s, settings.owner_telegram_id)
            cal = await s.get(Calendar, settings.test_calendar_id)
            if (
                not cal
                or cal.title.strip().casefold() != TEST_TITLE
                or cal.section != "view"
                or cal.busy
                or cal.notify_changes
            ):
                raise ValueError("test_calendar_guard")
            row = await s.get(ScheduleState, settings.owner_telegram_id)
            payload = vault.open_json(row.payload_cipher)
            record = payload.get("flow_b_probe")
            if not record or record.get("cleaned"):
                record = dict(id=uuid4().hex, marker=uuid4().hex, cleaned=False)
                payload["flow_b_probe"] = record
                row.payload_cipher = vault.seal_json(payload)
        identifier, marker = record["id"], record["marker"]

        async def get():
            response = await api.request("GET", cal.google_id, cal.account_id, identifier)
            if response.status_code in (404, 410):
                return None
            if response.status_code != 200:
                raise ValueError("read_failed")
            value = response.json()
            if value.get("status") == "cancelled":
                return None
            if (
                value.get("extendedProperties", {}).get("private", {}).get("lesha_flow_probe")
                != marker
            ):
                raise ValueError("marker_mismatch")
            return value

        async def cleanup():
            value = await get()
            if value:
                response = await api.request(
                    "DELETE",
                    cal.google_id,
                    cal.account_id,
                    identifier,
                    headers={"If-Match": value["etag"]},
                    params={"sendUpdates": "none"},
                )
                if response.status_code not in (204, 404, 410):
                    raise ValueError("cleanup_failed")
            if await get() is not None:
                raise ValueError("cleanup_not_confirmed")
            async with sessions.begin() as s:
                await lock_owner(s, settings.owner_telegram_id)
                row = await s.get(ScheduleState, settings.owner_telegram_id)
                payload = vault.open_json(row.payload_cipher)
                payload["flow_b_probe"]["cleaned"] = True
                row.payload_cipher = vault.seal_json(payload)

        async def page(state, own=None):
            result = []
            for _ in range(20):
                result += await handler.page(cal, state, own or {})
                if not state.get("page"):
                    return [c for c in result if (c["after"] or c["before"])["id"] == identifier]
            raise ValueError("paging_limit")

        if await get():
            await cleanup()
            print(json.dumps(dict(recovered_cleanup=True)))
            return
        state = {}
        await page(state)
        start = (now() + timedelta(days=10)).replace(second=0, microsecond=0)
        body = dict(
            id=identifier,
            summary="[тест] проверка нового списка изменений",
            start={"dateTime": start.isoformat()},
            end={"dateTime": (start + timedelta(minutes=15)).isoformat()},
            reminders={"useDefault": False},
            extendedProperties={"private": {"lesha_flow_probe": marker}},
        )
        try:
            response = await api.request(
                "POST", cal.google_id, cal.account_id, json=body, params={"sendUpdates": "none"}
            )
            if response.status_code not in (200, 201):
                raise ValueError("create_failed")
            created = await page(state)
            assert len(created) == 1 and created[0]["before"] is None
            current = await get()
            response = await api.request(
                "PATCH",
                cal.google_id,
                cal.account_id,
                identifier,
                headers={"If-Match": current["etag"]},
                params={"sendUpdates": "none"},
                json=dict(
                    location="тестовое место",
                    description="новое описание",
                    start={"dateTime": (start + timedelta(minutes=30)).isoformat()},
                    end={"dateTime": (start + timedelta(minutes=45)).isoformat()},
                ),
            )
            assert response.status_code == 200
            changed = await page(state)
            assert len(changed) == 1 and changed[0]["before"] and changed[0]["after"]
            rendered = render_changes({"a": changed[0]}, "Europe/Moscow")
            assert (
                "было:" in rendered
                and "тестовое место" in rendered
                and "новое описание" in rendered
            )
            current = await get()
            response = await api.request(
                "PATCH",
                cal.google_id,
                cal.account_id,
                identifier,
                headers={"If-Match": current["etag"]},
                params={"sendUpdates": "none"},
                json=dict(location="собственная правка"),
            )
            assert response.status_code == 200
            own = {identifier: dict(value=projection(response.json()), operation=marker)}
            assert await page(state, own) == []
            current = await get()
            response = await api.request(
                "PATCH",
                cal.google_id,
                cal.account_id,
                identifier,
                headers={"If-Match": current["etag"]},
                params={"sendUpdates": "none"},
                json=dict(location="внешняя правка"),
            )
            assert response.status_code == 200
            assert len(await page(state, own)) == 1
            await cleanup()
            cancelled = await page(state)
            assert len(cancelled) == 1 and cancelled[0]["after"] is None
            print(
                json.dumps(
                    dict(
                        created=True,
                        changed=True,
                        concrete_diff=True,
                        own_echo_suppressed=True,
                        subsequent_external_visible=True,
                        cancelled=True,
                        test_event_cleaned=True,
                        calendar_preferences_unchanged=True,
                        telegram_dialog_test=False,
                    )
                )
            )
        finally:
            await cleanup()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
