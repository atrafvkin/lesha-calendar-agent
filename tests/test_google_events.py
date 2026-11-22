import json
from copy import deepcopy
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from app.google import GoogleProblem
from app.google_events import EVENTS_URL, GoogleEvents, confirmed_result, event_body


def adapter(settings):
    client = GoogleEvents(settings, None, None, None)
    client.token = AsyncMock(return_value=("synthetic-token", "account"))
    return client


def calendar(identifier="busy"):
    return {
        "id": 1,
        "google_id": identifier,
        "title": identifier,
        "busy": True,
        "available": True,
        "role": "owner",
        "timezone": "Europe/Moscow",
    }


def existing(identifier="e", **extra):
    return dict(
        {
            "id": identifier,
            "summary": "synthetic",
            "start": {"dateTime": "2035-11-21T15:00:00+03:00"},
            "end": {"dateTime": "2035-11-21T16:00:00+03:00"},
        },
        **extra,
    )


@respx.mock
async def test_paginated_expanded_busy_events_and_saved_flags(settings):
    client = adapter(settings)
    route = respx.get(EVENTS_URL + "/busy/events").mock(
        side_effect=[
            httpx.Response(
                200, json={"items": [existing(recurringEventId="series")], "nextPageToken": "p2"}
            ),
            httpx.Response(
                200,
                json={
                    "items": [
                        existing("free", transparency="transparent"),
                        {"id": "cancelled", "status": "cancelled"},
                        {
                            "id": "all-day",
                            "start": {"date": "2035-11-21"},
                            "end": {"date": "2035-11-22"},
                        },
                    ],
                    "timeZone": "Europe/Moscow",
                },
            ),
        ]
    )
    result = await client.conflicts(
        [calendar(), dict(calendar("ignored"), busy=False)],
        "2035-11-21T15:30:00+03:00",
        "2035-11-21T16:30:00+03:00",
        "account",
    )
    assert len(result) == 2 and route.call_count == 2
    assert route.calls[0].request.url.params["singleEvents"] == "true"
    assert route.calls[1].request.url.params["pageToken"] == "p2"


@respx.mock
async def test_failed_later_page_is_not_free(settings):
    client = adapter(settings)
    respx.get(EVENTS_URL + "/busy/events").mock(
        side_effect=[
            httpx.Response(200, json={"items": [], "nextPageToken": "p2"}),
            httpx.Response(503),
        ]
    )
    with pytest.raises(GoogleProblem, match="check_failed"):
        await client.conflicts(
            [calendar()], "2035-11-21T15:00:00+03:00", "2035-11-21T16:00:00+03:00", "account"
        )


@respx.mock
async def test_insert_has_stable_id_and_no_invitations(settings):
    client = adapter(settings)
    draft = {
        "summary": "synthetic",
        "location": "",
        "description": "",
        "start": "2035-11-21T15:00:00+03:00",
        "end": "2035-11-21T16:00:00+03:00",
    }
    body = event_body("request", "abcd1234", draft)
    op = {"google_id": "busy", "account": "account", "body": body}
    route = respx.post(EVENTS_URL + "/busy/events").mock(return_value=httpx.Response(503))
    with pytest.raises(GoogleProblem, match="write_uncertain"):
        await client.insert(op)
    assert route.call_count == 1
    sent = json.loads(route.calls[0].request.content)
    assert sent["id"] == "abcd1234" and "attendees" not in sent
    assert route.calls[0].request.url.params["sendUpdates"] == "none"
    assert sent["reminders"] == {"useDefault": False}
    get = respx.get(EVENTS_URL + "/busy/events/abcd1234").mock(return_value=httpx.Response(404))
    assert await client.get(op) is None and get.call_count == 1
    get.mock(return_value=httpx.Response(500))
    with pytest.raises(GoogleProblem, match="write_uncertain"):
        await client.get(op)
    confirmed = dict(
        deepcopy(body), htmlLink="https://calendar.google.com/calendar/event?eid=synthetic"
    )
    assert confirmed_result(confirmed, op, "request")["id"] == body["id"]
    assert confirmed_result(deepcopy(body), op, "request")["htmlLink"] is None
    confirmed["extendedProperties"]["private"]["lesha_request"] = "different-request"
    with pytest.raises(GoogleProblem, match="write_uncertain"):
        confirmed_result(confirmed, op, "request")


@respx.mock
async def test_series_reads_range_once_and_checks_later_instances(settings):
    client = adapter(settings)
    intervals = [
        {"start": "2035-11-21T15:30:00+03:00", "end": "2035-11-21T16:30:00+03:00"},
        {"start": "2035-11-28T15:30:00+03:00", "end": "2035-11-28T16:30:00+03:00"},
    ]
    later = existing(
        "later",
        start={"dateTime": "2035-11-28T15:45:00+03:00"},
        end={"dateTime": "2035-11-28T16:00:00+03:00"},
    )
    touching = existing(
        "touch",
        start={"dateTime": "2035-11-21T16:30:00+03:00"},
        end={"dateTime": "2035-11-21T17:00:00+03:00"},
    )
    ignored = existing(
        "gap",
        start={"dateTime": "2035-11-24T15:45:00+03:00"},
        end={"dateTime": "2035-11-24T16:00:00+03:00"},
    )
    own = existing("own_instance", recurringEventId="our-parent")
    route = respx.get(EVENTS_URL + "/busy/events").mock(
        return_value=httpx.Response(200, json={"items": [later, touching, ignored, own]})
    )
    result = await client.conflicts(
        [calendar()],
        intervals[0]["start"],
        intervals[-1]["end"],
        "account",
        exclude="our-parent",
        intervals=intervals,
    )
    assert len(result) == 1 and route.call_count == 1
    assert result[0]["occurrence"] == "2035-11-28T12:30:00+00:00"
    assert route.calls[0].request.url.params["timeMax"] == intervals[-1]["end"]


async def test_conditional_header_is_forwarded_without_overriding_authorization(settings):
    from unittest.mock import AsyncMock

    import httpx
    import respx

    from app.google_events import GoogleEvents

    api = GoogleEvents(settings, None, None, None)
    api.token = AsyncMock(return_value=("test-access", None))
    with respx.mock as router:
        route = router.patch(
            "https://www.googleapis.com/calendar/v3/calendars/cal/events/event"
        ).mock(return_value=httpx.Response(200, json={"id": "event"}))
        await api.request(
            "PATCH",
            "cal",
            "account",
            "event",
            headers={"If-Match": '"version"'},
            json={"summary": "test"},
        )
        assert route.calls[0].request.headers["if-match"] == '"version"'
        assert route.calls[0].request.headers["authorization"] == "Bearer test-access"
