from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.event_cards import card, known_details
from app.event_rules import simple_answer
from app.telegram_ui import TelegramUI
from app.time_display import timezone_label
from tests.test_dialog import payload
from tests.test_security import incoming


@pytest.mark.parametrize(
    "name,reference,expected",
    [
        ("Europe/Moscow", "2026-11-28T04:00:00+00:00", "(utc+3)"),
        ("Europe/Berlin", "2026-07-01T10:00", "(utc+2)"),
        ("Europe/Berlin", "2026-12-01T10:00", "(utc+1)"),
        ("+05:30", "2026-11-28T10:00", "(utc+5:30)"),
        ("-03:30", "2026-11-28T10:00", "(utc-3:30)"),
        ("Europe/London", "2026-12-01T10:00", "(utc+0)"),
    ],
)
def test_offset_uses_actual_event_date_and_fractional_zones(name, reference, expected):
    assert timezone_label(name, reference) == expected


def test_ambiguous_local_time_does_not_display_guessed_offset():
    assert timezone_label("Europe/Berlin", "2026-10-25T02:30") is None
    assert timezone_label("Europe/Berlin", "2026-03-29T02:30") is None
    assert timezone_label("invalid", "2026-01-01T10:00") is None


@pytest.mark.parametrize("text,stored", [("(utc+3)", "+03:00"), ("utc-3:30", "-03:30")])
def test_prompt_offset_format_can_be_answered_without_gpt(proposal, text, stored):
    result = simple_answer(proposal, "timezone", text)
    assert result["timezone"] == stored and result["timezone_explicit"]
    assert simple_answer(proposal, "timezone", "(utc+15)") is None


@pytest.mark.parametrize(
    "end,interval",
    [
        ("2026-11-28T06:30:00Z", "28 ноября (суббота) 07:00–09:30"),
        ("2026-11-29T06:30:00Z", "28 ноября (суббота) 07:00–29 ноября (воскресенье) 09:30"),
    ],
)
def test_conflict_has_no_timezone_and_retains_overnight_date(proposal, end, interval):
    req = SimpleNamespace(id="x" * 32, revision=1, status="conflict")
    p = payload(proposal)
    p["timezone_snapshot"] = "Europe/Moscow"
    p["conflicts"] = [
        dict(title="занято", calendar="личный", start="2026-11-28T04:00:00Z", end=end)
    ]
    text = card(req, p)["text"]
    assert interval in text
    assert all(s not in text for s in ("часовой пояс", "utc", "+0300", "Europe/Moscow"))
    proposal.update(date="2026-07-01", timezone="Europe/Berlin", timezone_explicit=True)
    assert "(utc+2)" in known_details(proposal, p)


async def test_menu_status_and_confirmation_use_same_format(settings):
    owner = SimpleNamespace(
        timezone="Europe/Moscow", default_duration_minutes=60, morning_time="07:00"
    )
    google = SimpleNamespace(connection=AsyncMock(return_value=SimpleNamespace(status="connected")))
    ui = TelegramUI(settings, None, google, None, None)
    for action in ("timezone", "status", "tz:Europe/Moscow"):
        view = await ui.render(None, owner, incoming(callback=action))
        assert "(utc+3)" in view["text"] and "Europe/Moscow" not in view["text"]
    assert owner.timezone == "Europe/Moscow"
