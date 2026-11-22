"""Bounded live conditional mutation check, one marked test series, no owner updates."""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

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
            record = payload.get("flow_c_probe")
            if not record or record.get("cleaned"):
                record = dict(id=uuid4().hex, marker=uuid4().hex, cleaned=False)
                payload["flow_c_probe"] = record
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
                payload["flow_c_probe"]["cleaned"] = True
                row.payload_cipher = vault.seal_json(payload)

        if await get():
            await cleanup()
            print(json.dumps(dict(recovered_cleanup=True)))
            return
        start = (now() + timedelta(days=10)).replace(second=0, microsecond=0)
        body = dict(
            id=identifier,
            summary="[тест] проверка изменения серии",
            start={"dateTime": start.isoformat(), "timeZone": "Europe/Moscow"},
            end={
                "dateTime": (start + timedelta(minutes=15)).isoformat(),
                "timeZone": "Europe/Moscow",
            },
            recurrence=["RRULE:FREQ=WEEKLY;COUNT=3"],
            reminders={"useDefault": False},
            extendedProperties={"private": {"lesha_flow_probe": marker}},
        )
        try:
            response = await api.request(
                "POST", cal.google_id, cal.account_id, json=body, params={"sendUpdates": "none"}
            )
            if response.status_code not in (200, 201):
                raise ValueError("create_failed")
            current = await get()
            original_etag = current["etag"]
            response = await api.request(
                "GET",
                cal.google_id,
                cal.account_id,
                identifier,
                instances=True,
                params=dict(maxResults="10", showDeleted="false"),
            )
            assert response.status_code == 200
            instances = response.json()["items"]
            assert len(instances) == 3
            instance = instances[0]
            assert instance["recurringEventId"] == identifier
            response = await api.request(
                "PATCH",
                cal.google_id,
                cal.account_id,
                instance["id"],
                headers={"If-Match": instance["etag"]},
                params={"sendUpdates": "none"},
                json=dict(location="только эта встреча"),
            )
            assert response.status_code == 200
            assert not (await get()).get("location")
            current = await get()
            response = await api.request(
                "PATCH",
                cal.google_id,
                cal.account_id,
                identifier,
                headers={"If-Match": current["etag"]},
                params={"sendUpdates": "none"},
                json=dict(
                    description="изменение всей серии",
                    extendedProperties={
                        "private": {"lesha_flow_probe": marker, "lesha_mutation": marker}
                    },
                ),
            )
            assert response.status_code == 200
            current = await get()
            assert current["description"] == "изменение всей серии"
            assert current["extendedProperties"]["private"]["lesha_mutation"] == marker
            stale = await api.request(
                "PATCH",
                cal.google_id,
                cal.account_id,
                identifier,
                headers={"If-Match": original_etag},
                params={"sendUpdates": "none"},
                json=dict(description="эта правка не должна пройти"),
            )
            assert stale.status_code == 412
            assert (await get())["description"] == "изменение всей серии"
            await cleanup()
            print(
                json.dumps(
                    dict(
                        series_created=True,
                        instance_changed_only=True,
                        parent_changed=True,
                        etag_conflict_protected=True,
                        marker_reconciled=True,
                        deleted_and_cleaned=True,
                        move_live_checked=False,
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
