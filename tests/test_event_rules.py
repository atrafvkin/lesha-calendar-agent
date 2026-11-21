from datetime import datetime

import pytest

from app.event_rules import (
    NeedsField,
    busy_interval,
    local_instant,
    overlaps,
    resolve_draft,
    simple_answer,
    unsupported_source,
    zone,
)


@pytest.fixture
def context():
    return {
        "received_at": "2026-11-20T12:00:00+03:00",
        "reference_at": "2026-11-20T12:00:00+03:00",
        "source_kind": "text",
        "timezone_snapshot": "Europe/Moscow",
        "default_duration_minutes": 60,
    }


def resolve(proposal, context):
    return resolve_draft(proposal, context, [{"id": 1}])


def test_default_duration_and_snapshot(proposal, context):
    draft = resolve(proposal, context)
    assert draft["start"] == "2026-11-21T15:30:00+03:00"
    assert draft["end"] == "2026-11-21T16:30:00+03:00"
    assert draft["duration_source"] == "default"


def test_explicit_end_and_zone_take_priority(proposal, context):
    proposal.update(timezone="Europe/Berlin", timezone_explicit=True, end_time="16:15")
    draft = resolve(proposal, context)
    assert draft["start"].endswith("+01:00")
    assert draft["end"] == "2026-11-21T16:15:00+01:00"
    proposal.update(end_time=None, duration_minutes=45, timezone="+04:00")
    assert resolve(proposal, context)["end"] == "2026-11-21T16:15:00+04:00"


@pytest.mark.parametrize(
    "changes,field",
    [
        ({"date": None}, "date"),
        ({"date": "2026-02-30"}, "date"),
        ({"date_precision": "yearless", "date": None}, "date"),
        ({"date": "2026-11-19"}, "date"),
        ({"weekday": 0}, "date"),
        ({"start_time": None}, "time"),
        ({"exact_start": False}, "time"),
        ({"start_time": "25:00"}, "time"),
        ({"end_time": "14:00"}, "time"),
        ({"duration_minutes": 0}, "time"),
        ({"calendar_id": 9, "candidate_calendar_ids": [1, 2]}, "calendar"),
        ({"intent": "recurring"}, "unsupported"),
        ({"intent": "multiple"}, "unsupported"),
    ],
)
def test_incomplete_or_ambiguous_does_not_write(proposal, context, changes, field):
    proposal.update(changes)
    with pytest.raises(NeedsField) as exc:
        resolve(proposal, context)
    assert exc.value.field == field


def test_forward_reference_must_exist_and_old_date_stays_old(proposal, context):
    context.update(source_kind="forward", reference_at=None)
    proposal["date_precision"] = "relative"
    with pytest.raises(NeedsField, match="forward_date"):
        resolve(proposal, context)
    context["reference_at"] = "2026-10-01T15:00:00+03:00"
    proposal["date"] = "2026-10-02"
    with pytest.raises(NeedsField, match="past"):
        resolve(proposal, context)


@pytest.mark.parametrize("day", ["2026-03-29", "2026-10-25"])
def test_dst_gap_and_fold_need_clarification(day):
    with pytest.raises(NeedsField, match="dst"):
        local_instant(day, "02:30", zone("Europe/Berlin"))
    # An explicit offset identifies a unique instant even during the fold.
    assert local_instant(day, "02:30", zone("+02:00")).utcoffset().total_seconds() == 7200


def test_simple_answers_do_not_need_model_and_preserve_fields(proposal):
    answer = simple_answer(proposal, "time", "9:15")
    assert answer["start_time"] == "09:15"
    assert answer["summary"] == proposal["summary"]
    assert answer["calendar_id"] == 1
    assert proposal["start_time"] == "15:30"
    assert simple_answer(proposal, "date", "22.11.2026")["date"] == "2026-11-22"
    assert simple_answer(proposal, "time", "после шести") is None


def test_unsupported_recurring_and_url_fail_closed():
    assert unsupported_source("каждую среду тренировка") is None
    assert unsupported_source("ежемесячно тренировка") == "recurring"
    assert unsupported_source("встреча https://example.com") == "unsupported"
    assert unsupported_source("встреча завтра в 18:00") is None


def test_existing_events_half_open_and_busy_semantics():
    event = {
        "start": {"dateTime": "2026-11-21T15:00:00+03:00"},
        "end": {"dateTime": "2026-11-21T16:00:00+03:00"},
        "recurringEventId": "existing-series",
    }
    interval = busy_interval(event, "Europe/Moscow")
    assert not overlaps(
        interval,
        (
            datetime.fromisoformat("2026-11-21T16:00+03:00"),
            datetime.fromisoformat("2026-11-21T17:00+03:00"),
        ),
    )
    assert overlaps(
        interval,
        (
            datetime.fromisoformat("2026-11-21T15:59+03:00"),
            datetime.fromisoformat("2026-11-21T17:00+03:00"),
        ),
    )
    assert busy_interval({"status": "cancelled"}, "Europe/Moscow") is None
    assert busy_interval(dict(event, transparency="transparent"), "Europe/Moscow") is None
    assert (
        busy_interval(
            dict(event, attendees=[{"self": True, "responseStatus": "declined"}]),
            "Europe/Moscow",
        )
        is None
    )
    all_day = busy_interval(
        {"start": {"date": "2026-11-21"}, "end": {"date": "2026-11-22"}},
        "Europe/Berlin",
    )
    assert all_day[0].isoformat() == "2026-11-20T23:00:00+00:00"
    assert (all_day[1] - all_day[0]).total_seconds() == 86400
    with pytest.raises(NeedsField, match="invalid_google_event"):
        busy_interval({"start": {}}, "Europe/Moscow")


def test_simple_start_preserves_explicit_end(proposal, context):
    proposal.update(start_time=None, exact_start=False, end_time="16:15")
    updated = simple_answer(proposal, "time", "15:30")
    assert resolve(updated, context)["end"] == "2026-11-21T16:15:00+03:00"


def test_relative_date_checked_against_frozen_original(proposal, context):
    proposal.update(date_precision="relative", date="2026-11-22")
    context["text"] = "завтра в 15:30"
    with pytest.raises(NeedsField, match="ambiguity"):
        resolve(proposal, context)
    proposal["date"] = "2026-11-21"
    assert resolve(proposal, context)["start"].startswith("2026-11-21")


@pytest.mark.parametrize(
    "ambiguities,expected",
    [(["Время встречи не указано"], "time"), (["time unclear", "date unclear"], "date")],
)
def test_time_only_ambiguity_requests_clock_without_clearing_date_problem(
    proposal, context, ambiguities, expected
):
    proposal.update(start_time=None, exact_start=False, ambiguities=ambiguities)
    with pytest.raises(NeedsField) as exc:
        resolve(proposal, context)
    assert exc.value.field == expected
