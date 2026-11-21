from datetime import UTC, date

from app.schedule_view import day_bounds, overlap_pairs, project_event, render_schedule

DAY = date(2026, 11, 22)
CAL = {"google_id": "a", "section": "mine", "timezone": "Europe/Moscow"}


def event(start="2026-11-22T10:00:00+03:00", end="2026-11-22T11:00:00+03:00", **kwargs):
    return {
        "id": "one",
        "summary": "<встреча>",
        "start": {"dateTime": start},
        "end": {"dateTime": end},
        **kwargs,
    }


def test_empty_has_three_sections():
    result = render_schedule(DAY, "Europe/Moscow", [])
    assert result.count("событий нет") == 3
    assert all(x in result for x in ("моё расписание", "расписание оли", "домашний персонал"))


def test_unavailable_is_not_empty():
    result = render_schedule(DAY, "Europe/Moscow", [], ["mine"])
    assert result.count("событий нет") == 2
    assert "неполное" in result


def test_cross_midnight_and_html():
    row = project_event(
        event(
            "2026-11-21T23:00:00+03:00", "2026-11-22T01:00:00+03:00", htmlLink="javascript:alert(1)"
        ),
        CAL,
        "Europe/Moscow",
        DAY,
    )
    result = render_schedule(DAY, "Europe/Moscow", [row])
    assert "00:00–01:00 (со вчера)" in result
    assert "&lt;встреча&gt;" in result and "javascript:" not in result
    assert "+0300" not in result


def test_all_day_exclusive_end_and_cancelled():
    source = {"id": "day", "start": {"date": "2026-11-22"}, "end": {"date": "2026-11-23"}}
    row = project_event(source, CAL, "Europe/Moscow", DAY)
    assert "весь день" in render_schedule(DAY, "Europe/Moscow", [row])
    assert project_event(source, CAL, "Europe/Moscow", date(2026, 11, 23)) is None
    assert project_event(event(status="cancelled"), CAL, "Europe/Moscow", DAY) is None


def test_only_personal_overlaps_and_half_open():
    a = project_event(event(), CAL, "Europe/Moscow", DAY)
    b = project_event(event(id="two"), {**CAL, "section": "olya"}, "Europe/Moscow", DAY)
    c = project_event(event(id="three"), {**CAL, "section": "household"}, "Europe/Moscow", DAY)
    assert not overlap_pairs([a, b, c])
    assert len(overlap_pairs([a, {**b, "section": "mine"}])) == 1
    d = project_event(
        event("2026-11-22T11:00:00+03:00", "2026-11-22T12:00:00+03:00"), CAL, "Europe/Moscow", DAY
    )
    assert not overlap_pairs([a, d])


def test_day_lengths_dst():
    for day, hours in [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)]:
        a, b = day_bounds(day, "Europe/Berlin")
        assert (b.astimezone(UTC) - a.astimezone(UTC)).total_seconds() == hours * 3600
