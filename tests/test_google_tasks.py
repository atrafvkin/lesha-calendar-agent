from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from sqlalchemy import select

from app.db import EventJob, TaskAccess, now
from app.google import TASK_SCOPES, TASK_WRITE_SCOPES, GoogleProblem
from app.google_tasks import BASE, day_items, save_access, schedule_tasks
from app.main import create_app
from app.schedule_view import render_schedule
from app.task_menu import load, render
from app.task_rollover import plan_night, roll_night

DAY = date(2026, 11, 22)
ITEM = {
    "id": "one",
    "due": "2026-11-22T00:00:00.000Z",
    "status": "needsAction",
    "title": "дом <&>",
    "etag": '"rev1"',
}


async def test_day_filter_pages_and_render():
    def respond(req):
        assert req.method == "GET"
        query = req.url.params
        assert query["dueMax"].startswith("2026-11-23") and query["dueMin"].startswith("2026-11-21")
        if query.get("pageToken"):
            return httpx.Response(
                200, json={"items": [ITEM, dict(ITEM, id="two", due="2026-11-23")]}
            )
        return httpx.Response(
            200,
            json={
                "nextPageToken": "more",
                "items": [
                    ITEM,
                    dict(ITEM, id="done", status="completed"),
                    dict(ITEM, id="old", due="2026-11-20"),
                    dict(ITEM, id="hidden", hidden=True),
                    dict(ITEM, id="gone", deleted=True),
                    {"id": "unscheduled", "status": "needsAction"},
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await day_items(client, "a/b", "list", DAY) == [ITEM]
    rendered = render_schedule(DAY, "Europe/Moscow", [], tasks=["дом <&>"])
    assert rendered.split("<b>задачи</b>")[1] == "\n• дом &lt;&amp;&gt;"
    assert "задач нет" in render_schedule(DAY, "UTC", [], tasks=[])
    assert "задач нет" not in render_schedule(DAY, "UTC", [], tasks=[], tasks_unavailable=True)


async def setup_access(db, write):
    sessions, google, vault, settings = db
    scopes = TASK_WRITE_SCOPES if write else TASK_SCOPES
    async with sessions.begin() as s:
        conn = await google.connection(s)
        conn.status, conn.account_calendar_id, conn.refresh_cipher = (
            "connected",
            "account",
            vault.seal("calendar"),
        )
        token = dict(
            scope=" ".join(scopes), refresh_token="tasks", access_token="access", expires_in=3600
        )
        await save_access(s, google, conn, token, [{"primary": True, "id": "account"}], write=write)
        await s.flush()
        row = await s.get(TaskAccess, (conn.owner_id, "account"))
        row.lists_cipher = vault.seal_json(["selected"])
    return SimpleNamespace(
        settings=settings,
        vault=vault,
        sessions=sessions,
        events=SimpleNamespace(google=google),
        clock=lambda: datetime(2026, 11, 22, 20, 55, tzinfo=UTC),
    )


async def test_optional_auth_denied_does_not_change_event_access(db):
    sessions, google, vault, settings = db
    await setup_access(db, False)
    async with sessions.begin() as s:
        url = await google.authorization_url(s, tasks=True, write_tasks=True)
        q = parse_qs(urlsplit(url).query)
        assert set(q["scope"][0].split()) == set(TASK_WRITE_SCOPES)
        assert await google.consume_state(s, q["state"][0])  # consumed URLs cannot be repurposed
        url = await google.authorization_url(s, tasks=True)
        q = parse_qs(urlsplit(url).query)
        assert set(q["scope"][0].split()) == set(TASK_SCOPES)
    app = create_app(settings, bot_override=AsyncMock())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://app"
    ) as c:
        assert (
            await c.get(
                "/oauth/google/callback", params={"state": q["state"][0], "error": "access_denied"}
            )
        ).status_code == 400
    async with sessions.begin() as s:
        conn = await google.connection(s)
        assert conn.status == "connected" and vault.open(conn.refresh_cipher) == "calendar"
        row = await s.get(TaskAccess, (conn.owner_id, "account"))
        with pytest.raises(GoogleProblem, match="account_changed"):
            await save_access(s, google, conn, {}, [{"id": "other", "primary": True}], write=True)
        assert not row.rollover_enabled


async def test_selected_lists_and_partial_data(db):
    pipe = await setup_access(db, False)
    with respx.mock() as mock:
        mock.get(BASE + "/lists/selected/tasks").respond(200, json={"items": [ITEM]})
        assert await schedule_tasks(pipe, DAY, "Europe/Moscow") == (["дом <&>"], False)
        mock.get(BASE + "/lists/selected/tasks").respond(503)
        assert await schedule_tasks(pipe, DAY, "Europe/Moscow") == ([], True)
    async with pipe.sessions() as s:
        assert not (await s.scalars(select(EventJob))).all()


async def test_menu_selects_by_id_and_disables(db, monkeypatch):
    pipe = await setup_access(db, True)
    ui = SimpleNamespace(
        google=pipe.events.google, vault=pipe.vault, settings=pipe.settings, sessions=pipe.sessions
    )
    monkeypatch.setattr(
        "app.task_menu.task_lists", AsyncMock(return_value=[{"id": "selected", "title": "список"}])
    )

    async def click(data):
        catalogue = await load(ui, data)
        async with pipe.sessions.begin() as s:
            return await render(s, ui, data, catalogue, 42)

    first = await click("tasks")
    remove = first["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    await click(remove)
    await click(remove)
    await click("tasks:disable")
    async with pipe.sessions() as s:
        row = await s.get(TaskAccess, (ui.settings.owner_telegram_id, "account"))
        assert pipe.vault.open_json(row.lists_cipher) == [] and not row.rollover_enabled


async def night_job(pipe):
    async with pipe.sessions.begin() as s:
        row = await s.get(TaskAccess, (pipe.settings.owner_telegram_id, "account"))
        await plan_night(s, row, DAY, "Europe/Moscow", pipe.vault)
        await plan_night(s, row, DAY, "Europe/Moscow", pipe.vault)
        job = (await s.scalars(select(EventJob))).one()
        assert job.run_at == datetime(2026, 11, 22, 20, 55, tzinfo=UTC)
        job.lease_token, job.lease_until, job.status = (
            "lease",
            now() + timedelta(seconds=120),
            "running",
        )
        return job


async def test_night_replay_and_conflict(db):
    pipe = await setup_access(db, True)
    job = await night_job(pipe)
    with respx.mock() as mock:
        listing = mock.get(BASE + "/lists/selected/tasks").respond(
            200, json={"items": [ITEM, dict(ITEM, id="other", status="completed")]}
        )
        patch = mock.patch(BASE + "/lists/selected/tasks/one")
        patch.respond(412)
        with pytest.raises(GoogleProblem, match="tasks_retry_read"):
            await roll_night(pipe, job)
        listing.respond(200, json={"items": [dict(ITEM, etag='"rev2"')]})
        patch.respond(200, json=dict(ITEM, due="2026-11-23T00:00:00.000Z"))
        assert await roll_night(pipe, job) is False
        assert patch.calls.last.request.headers["if-match"] == '"rev2"'
        assert patch.calls.last.request.content == b'{"due":"2026-11-23T00:00:00.000Z"}'
        async with pipe.sessions() as s:
            restarted = await s.get(EventJob, job.id)
        assert await roll_night(pipe, restarted) is False and patch.call_count == 2


async def test_night_unknown_outcome_and_dates(db):
    pipe = await setup_access(db, True)
    job = await night_job(pipe)
    with respx.mock(assert_all_called=False) as mock:
        listing = mock.get(BASE + "/lists/selected/tasks").respond(200, json={"items": [ITEM]})
        patch = mock.patch(BASE + "/lists/selected/tasks/one").mock(
            side_effect=httpx.ReadTimeout("lost")
        )
        pipe.clock = lambda: datetime(2026, 11, 22, 20, 54, tzinfo=UTC)
        assert await roll_night(pipe, job) == job.run_at and not listing.called
        pipe.clock = lambda: datetime(2026, 11, 23, 4, tzinfo=UTC)
        with pytest.raises(GoogleProblem, match="tasks_retry_read"):
            await roll_night(pipe, job)
        listing.respond(200, json={"items": [dict(ITEM, due="2026-11-23T00:00:00Z")]})
        assert await roll_night(pipe, job) is False and patch.call_count == 1
        pipe.clock = lambda: datetime(2026, 11, 24, 4, tzinfo=UTC)
        assert await roll_night(pipe, job) is False and listing.call_count == 2


async def test_real_calendar_task_block_silent_including_old_tombstone():
    from app.calendar_sync import CalendarSync, projection
    from app.event_rules import busy_interval
    from app.schedule_view import project_event

    description = (
        "Изменения в названии, описании или прикрепленных файлах не сохранятся. "
        "Чтобы изменить данные, перейдите по ссылке https://tasks.google.com/task/some_id."
    )
    event = dict(
        id="taskblock",
        iCalUID="taskblock@google.com",
        summary="task",
        eventType="focusTime",
        description=description,
        start={"dateTime": "2026-11-22T11:10:00+03:00"},
        end={"dateTime": "2026-11-22T11:40:00+03:00"},
    )
    calendar = dict(google_id="cal", section="mine")
    assert project_event(event, calendar, "Europe/Moscow", DAY) is None
    assert busy_interval(event, "UTC") is None
    ordinary = dict(event, description="working session")
    assert project_event(ordinary, calendar, "Europe/Moscow", DAY)
    assert project_event(dict(event, eventType="default"), calendar, "Europe/Moscow", DAY)
    api = AsyncMock()
    pipe = SimpleNamespace(events=SimpleNamespace(request=api))
    sync = CalendarSync(pipe)
    cal = SimpleNamespace(id=1, title="mine", google_id="cal", account_id="account")
    state = {"events": {}, "token": "previous"}
    for incoming in [
        event,
        dict(event, summary="updated"),
        {"id": "taskblock", "status": "cancelled"},
    ]:
        api.return_value = httpx.Response(200, json={"items": [incoming], "nextSyncToken": "next"})
        assert await sync.page(cal, state, {}) == []
    state["events"]["taskblock"] = projection(event)
    assert await sync.page(cal, state, {}) == []
    api.return_value = httpx.Response(200, json={"items": [ordinary], "nextSyncToken": "new"})
    assert len(await sync.page(cal, state, {})) == 1
