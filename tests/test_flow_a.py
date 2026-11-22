from datetime import datetime
from types import SimpleNamespace

import pytest

from app.calendar_choice import calendar_answer, choose_calendar, ensure_default_calendar
from app.display import date_label
from app.event_cards import card
from app.event_rules import NeedsField, resolve_draft, simple_answer
from app.image_dates import guarded_date
from tests.test_dialog import payload
from tests.test_images import evidence


def context():
    return dict(
        received_at="2026-11-22T08:00:00+03:00",
        reference_at="2026-11-22T08:00:00+03:00",
        source_kind="voice",
        timezone_snapshot="Europe/Moscow",
        default_duration_minutes=60,
        text="поставь встречу сон сегодня с девяти до десяти утра",
    )


def test_diagnostic_prose_does_not_invalidate_known_voice_fields(proposal):
    proposal.update(
        summary="сон",
        date="2026-11-22",
        date_precision="relative",
        start_time="09:00",
        end_time="10:00",
        ambiguities=["duration default", "personal uncertain"],
    )
    result = resolve_draft(proposal, context(), [{"id": 1}])
    assert result["start"].endswith("09:00:00+03:00")
    assert result["end"].endswith("10:00:00+03:00")


def test_approximate_numeric_time_and_real_conflict(proposal):
    proposal.update(
        date="2026-11-22",
        start_time="14:00",
        exact_start=False,
        field_evidence=[dict(field="time", source="approximate", excerpt="часам к 2")],
    )
    assert resolve_draft(proposal, context(), [{"id": 1}])["duration_source"] == "default"
    proposal["field_evidence"] = [dict(field="time", source="conflict", excerpt="9 или 14")]
    with pytest.raises(NeedsField) as exc:
        resolve_draft(proposal, context(), [{"id": 1}])
    assert exc.value.field == "time" and proposal["date"] == "2026-11-22"
    proposal.update(start_time=None, field_evidence=[])
    with pytest.raises(NeedsField):
        resolve_draft(proposal, context(), [{"id": 1}])


@pytest.mark.parametrize(
    "anchor,received,expected",
    [
        ("21 ноября", "2026-11-22T08:00:00+03:00", "2026-11-22"),
        ("31 декабря", "2026-12-31T08:00:00+03:00", "2027-01-01"),
    ],
)
def test_yearless_visible_anchor_not_receipt_date(anchor, received, expected):
    ev = evidence(
        source="pixels",
        image_index=0,
        precision="relative",
        excerpt="завтра",
        visual_anchor=None,
        anchor_excerpt=anchor,
        relative_days=1,
    )
    assert guarded_date(
        expected, ev, [dict(caption="", reference_at=received)], "Europe/Moscow", None, received
    ) == (expected, True)
    ev["precision"] = "yearless"
    assert guarded_date(
        None, ev, [dict(caption="", reference_at=received)], "Europe/Moscow", None, received
    ) == (expected, True)
    ev["anchor_excerpt"] = ""
    assert guarded_date(
        expected, ev, [dict(caption="", reference_at=received)], "Europe/Moscow", None, received
    ) == (None, False)


def test_simple_title_preserves_other_fields_and_clears_only_title_conflict(proposal):
    proposal["field_evidence"] = [
        dict(field="summary", source="conflict", excerpt=""),
        dict(field="calendar", source="conflict", excerpt="two choices"),
    ]
    result = simple_answer(proposal, "summary", "отвезти компьютер в ремонт")
    assert all(result[k] == proposal[k] for k in ("date", "start_time", "end_time", "calendar_id"))
    assert result["field_evidence"] == [proposal["field_evidence"][1]]


def test_default_and_explicit_calendar_do_not_silently_replace_unavailable(proposal):
    calendars = [
        dict(id=1, title="[леша] - personal", section="mine"),
        dict(id=2, title="family", section="mine"),
    ]
    proposal["calendar_id"] = None
    choose_calendar(proposal, context(), calendars, 1)
    assert proposal["calendar_id"] == 1 and proposal["field_evidence"][-1]["source"] == "default"
    result = calendar_answer(proposal, "семейный", calendars)
    assert result["calendar_id"] == 2 and result["date"] == proposal["date"]
    result["calendar_id"] = 999
    with pytest.raises(NeedsField, match="calendar_unavailable"):
        choose_calendar(result, context(), calendars, 1)
    proposal.update(calendar_id=None, field_evidence=[])
    with pytest.raises(NeedsField, match="calendar_unavailable"):
        choose_calendar(proposal, context(), calendars, 999)


async def test_default_identifier_survives_title_change(db, proposal):
    from sqlalchemy import select

    from app.db import Calendar, Owner
    from tests.test_event_flow import setup

    h = await setup(db, proposal)
    async with h.sessions.begin() as s:
        owner = await s.get(Owner, 1234)
        first = await s.scalar(select(Calendar).order_by(Calendar.id))
        first.title = "[леша] - personal"
        await s.flush()
        await ensure_default_calendar(s, owner)
        assert owner.default_calendar_id == first.id
        first.title = "renamed"
        await ensure_default_calendar(s, owner)
        assert owner.default_calendar_id == first.id


def test_html_question_is_last_and_ordinary_zone_hidden(proposal):
    proposal.update(summary="<сон & отдых>", date="2026-11-22")
    req = SimpleNamespace(id="a" * 32, revision=1, status="awaiting", awaiting_field="summary")
    data = payload(proposal)
    data.update(reason="summary", timezone_snapshot="Europe/Moscow")
    rendered = card(req, data)
    assert rendered["parse_mode"] == "HTML"
    assert rendered["text"].startswith("<b>&lt;сон &amp; отдых&gt;</b>")
    assert rendered["text"].splitlines()[-1].startswith("<b>❓ ")
    assert "utc" not in rendered["text"] and "начало:" not in rendered["text"]
    assert "22 ноября (воскресенье)" in rendered["text"]
    proposal["summary"] = "<" * 300
    assert len(card(req, data)["text"]) < 4096
    assert date_label("2035-11-22", datetime(2026, 11, 22)).startswith("22 ноября 2035")


def test_resolved_relative_day_with_wrong_model_label(proposal):
    from app.event_rules import normalize_relative_precision

    p = dict(proposal, date="2026-11-22", date_precision="unknown")
    context = dict(
        source_kind="voice",
        text="сон сегодня с девяти до десяти утра",
        reference_at="2026-11-22T08:00:00+03:00",
        timezone_snapshot="Europe/Moscow",
    )
    normalize_relative_precision(p, context)
    assert p["date_precision"] == "relative"
    for change in (
        dict(source_kind="image"),
        dict(reference_at=None),
        dict(text="сегодня или завтра"),
    ):
        p["date_precision"] = "unknown"
        normalize_relative_precision(p, dict(context, **change))
        assert p["date_precision"] == "unknown"
    p.update(date="2026-11-23", date_precision="unknown")
    normalize_relative_precision(p, context)
    assert p["date_precision"] == "unknown"
