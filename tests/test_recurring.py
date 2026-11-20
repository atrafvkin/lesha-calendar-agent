from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.event_cards import card
from app.event_rules import NeedsField, resolve_draft, simple_answer
from app.google import GoogleProblem
from app.google_events import confirmed_result, event_body
from app.recurring import normalized_recurrence


def series(proposal, **changes):
    proposal.update(
        intent="recurring",
        date=None,
        date_precision="unknown",
        start_time="19:00",
        recurrence={
            "frequency": "weekly",
            "interval": 1,
            "weekdays": [4],
            "start_mode": "nearest",
            "until_date": None,
            "until_precision": "unknown",
            "count": None,
            "exclusions": False,
        },
    )
    proposal["recurrence"].update(changes)
    return proposal


def context(**changes):
    return dict(
        {
            "received_at": "2026-11-20T12:00:00+03:00",
            "reference_at": "2026-11-20T12:00:00+03:00",
            "source_kind": "text",
            "timezone_snapshot": "Europe/Moscow",
            "default_duration_minutes": 60,
        },
        **changes,
    )


def resolve(p, ctx=None):
    return resolve_draft(p, ctx if ctx is not None else context(), [{"id": 1}])


def test_nearest_today_and_next_week_and_indefinite(proposal):
    p = series(proposal)
    d = resolve(p)
    assert d["start"] == "2026-11-20T19:00:00+03:00"
    assert d["end"] == "2026-11-20T20:00:00+03:00"
    assert d["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=FR"]
    assert d["checked_count"] == 13 and d["has_unchecked"]
    assert d["horizon_until"] == "2027-02-18T19:00:00+03:00"
    p["start_time"] = "11:00"
    assert resolve(p)["start"] == "2026-11-27T11:00:00+03:00"


def test_multiple_days_count_includes_first_and_end_date_is_inclusive(proposal):
    p = series(proposal, weekdays=[1, 4], count=4)
    d = resolve(p)
    assert [i["start"][:10] for i in d["intervals"]] == [
        "2026-11-20",
        "2026-11-24",
        "2026-11-27",
        "2026-12-01",
    ]
    assert not d["has_unchecked"] and d["checked_until"] == "2026-12-01T20:00:00+03:00"
    p["recurrence"].update(count=None, until_date="2026-11-27", until_precision="explicit")
    d = resolve(p)
    assert len(d["intervals"]) == 3
    assert d["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=TU,FR;UNTIL=20261127T160000Z"]
    p["recurrence"]["until_date"] = "2026-11-28"
    assert resolve(p)["recurrence"] == d["recurrence"]


def test_not_before_and_exact_contradiction(proposal):
    p = series(proposal, weekdays=[2], start_mode="not_before")
    p.update(date="2026-11-23", date_precision="explicit")
    assert resolve(p)["start"].startswith("2026-11-25")
    p["recurrence"]["start_mode"] = "exact"
    with pytest.raises(NeedsField, match="series_first"):
        resolve(p)
    p["date"] = "2026-11-25"
    assert resolve(p)["start"].startswith("2026-11-25")


def test_horizon_excludes_day_90_but_reads_full_last_duration(proposal):
    p = series(proposal, weekdays=[2, 3, 4])
    p.update(start_time="23:30", duration_minutes=1440)
    d = resolve(p)
    assert d["horizon_until"] == "2027-02-18T23:30:00+03:00"
    assert d["intervals"][-1]["start"] == "2027-02-17T23:30:00+03:00"
    assert all(i["start"] < d["horizon_until"] for i in d["intervals"])
    # Duration may overlap the boundary even though starts on day 90 are excluded.
    assert d["busy_until"] == "2027-02-18T23:30:00+03:00"
    p["recurrence"]["weekdays"] = [0, 1, 2, 3, 4, 5, 6]
    p["end_time"] = "23:31"
    p["end_date"] = None
    # A short final occurrence ends on day 89, not the arbitrary horizon.
    assert resolve(p)["busy_until"] == "2027-02-17T23:31:00+03:00"


@pytest.mark.parametrize(
    "rec,field",
    [
        ({"frequency": "unsupported"}, "unsupported"),
        ({"interval": 2}, "unsupported"),
        ({"exclusions": True}, "unsupported"),
        ({"weekdays": []}, "series_days"),
        ({"weekdays": [7]}, "series_days"),
        ({"count": 0}, "series_end"),
        ({"count": 4, "until_date": "2026-12-01", "until_precision": "explicit"}, "series_end"),
        ({"until_date": "2026-11-19", "until_precision": "explicit"}, "series_end"),
        ({"until_date": "2026-12-01", "until_precision": "yearless"}, "series_end"),
    ],
)
def test_no_guessing_of_unsupported_or_contradictory_rules(proposal, rec, field):
    with pytest.raises(NeedsField) as exc:
        resolve(series(proposal, **rec))
    assert exc.value.field == field


def test_simple_clarifications_and_pinned_date_do_not_roll_forward(proposal):
    p = series(proposal)
    ctx = context()
    resolve(p, ctx)
    p = simple_answer(p, "time", "11:00")
    with pytest.raises(NeedsField, match="past"):
        resolve(p, ctx)  # Today's 19:00 was pinned. 11:00 is not silently next week.
    p = simple_answer(p, "date", "27.11.2026")
    assert resolve(p, ctx)["start"].startswith("2026-11-27")
    p = simple_answer(p, "series_end", "4")
    assert len(resolve(p, ctx)["intervals"]) == 4
    p = simple_answer(p, "series_end", "без даты окончания")
    assert "COUNT" not in resolve(p, ctx)["recurrence"][0]


def test_missing_time_and_old_forward_keep_reference(proposal):
    p = series(proposal)
    p.update(start_time=None, exact_start=False)
    with pytest.raises(NeedsField, match="exact_time"):
        resolve(p)
    p = simple_answer(p, "time", "19:00")
    assert resolve(p)["start"].startswith("2026-11-20")
    with pytest.raises(NeedsField, match="past"):
        resolve(p, context(source_kind="forward", reference_at="2026-10-01T12:00:00+03:00"))
    with pytest.raises(NeedsField, match="forward_date"):
        resolve(p, context(source_kind="forward", reference_at=None))


@pytest.mark.parametrize("first", ["2027-03-07", "2027-10-03"])
def test_dst_gap_fold_in_later_occurrence_requires_clarification(proposal, first):
    p = series(proposal, weekdays=[6], start_mode="exact")
    p.update(
        date=first,
        date_precision="explicit",
        timezone="Europe/Berlin",
        timezone_explicit=True,
        start_time="02:30",
    )
    with pytest.raises(NeedsField, match="series_dst"):
        resolve(p)


def test_dst_preserves_local_clock_and_offset_changes(proposal):
    p = series(proposal, weekdays=[6], start_mode="exact", count=4)
    p.update(
        date="2027-03-21",
        date_precision="explicit",
        timezone="Europe/Berlin",
        timezone_explicit=True,
        start_time="19:00",
        end_time="19:45",
    )
    d = resolve(p)
    assert d["intervals"][0]["start"].endswith("19:00:00+01:00")
    assert d["intervals"][1]["start"].endswith("19:00:00+02:00")
    for i in d["intervals"]:
        a, b = (datetime.fromisoformat(i[k]).astimezone(UTC) for k in ("start", "end"))
        assert (b - a).total_seconds() == 2700
    p["timezone"] = "+03:00"
    with pytest.raises(NeedsField, match="series_zone"):
        resolve(p)


def test_parent_confirmation_checks_rule_and_zone_not_only_first_event(proposal):
    d = resolve(series(proposal, count=4))
    body = event_body("request", "abcd1234", d)
    op = {"body": body}
    found = dict(deepcopy(body), htmlLink="https://calendar.google.com/event?eid=test")
    found["recurrence"] = ["RRULE:COUNT=4;INTERVAL=1;WKST=MO;BYDAY=FR;FREQ=WEEKLY"]
    assert confirmed_result(found, op, "request")["id"] == "abcd1234"
    for change in (
        {"recurrence": []},
        {"recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=FR"]},
        {"recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=FR;COUNT=5"]},
        {"start": dict(body["start"], timeZone="Europe/Berlin")},
    ):
        with pytest.raises(GoogleProblem, match="write_uncertain"):
            confirmed_result(dict(found, **change), op, "request")
    with pytest.raises(ValueError):
        normalized_recurrence(["RRULE:FREQ=WEEKLY;BYDAY=FR;COUNT=4", "EXDATE:20261127"])


def test_series_card_never_claims_infinite_series_is_all_free(proposal):
    p = series(proposal)
    ctx = context()
    d = resolve(p, ctx)
    req = SimpleNamespace(id="a" * 32, revision=1, status="succeeded")
    payload = dict(
        ctx,
        parsed=p,
        resolved=d,
        calendar_title="test",
        calendars=[{"id": 1, "title": "test"}],
        result={"htmlLink": "https://example.com/event"},
    )
    rendered = card(req, payload)
    assert "серия добавлена" in rendered["text"]
    assert "без даты окончания" in rendered["text"]
    assert "последующие даты не проверялись" in rendered["text"]
    assert "18.02.2027 19:00" in rendered["text"]


def test_long_occurrence_is_checked_past_horizon(proposal):
    p = series(proposal, weekdays=[2, 4], start_mode="exact")
    p.update(date="2026-11-20", date_precision="explicit", end_date="2026-11-22", end_time="19:00")
    d = resolve(p)
    assert d["intervals"][-1]["start"] == "2027-02-17T19:00:00+03:00"
    assert d["busy_until"] == "2027-02-19T19:00:00+03:00"
    assert d["horizon_until"] == "2027-02-18T19:00:00+03:00"


@pytest.mark.parametrize("clock", ["25:00", "02:30"])
def test_first_occurrence_bad_clock_is_clarification(proposal, clock):
    p = series(proposal, weekdays=[6], start_mode="exact")
    p.update(
        date="2027-03-28",
        date_precision="explicit",
        timezone="Europe/Berlin",
        timezone_explicit=True,
        start_time=clock,
    )
    with pytest.raises(NeedsField) as exc:
        resolve(p)
    assert exc.value.field == "time"


def test_matching_count_and_until_are_not_ambiguous(proposal):
    p = series(proposal, count=2, until_date="2026-11-27", until_precision="explicit")
    d = resolve(p)
    assert d["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=FR;COUNT=2"]
    assert [i["start"][:10] for i in d["intervals"]] == ["2026-11-20", "2026-11-27"]
