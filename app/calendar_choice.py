"""Stable default and explicit aliases; never learn a default from a one-off correction."""

import re

from sqlalchemy import select

from app.db import Calendar, GoogleConnection
from app.event_rules import NeedsField, clear_field_evidence
from app.profile import LEGACY


def normalized(value):
    return " ".join(value.casefold().replace("ё", "е").split())


async def ensure_default_calendar(session, owner, profile=LEGACY):
    if owner.default_calendar_id is not None:
        return
    connection = await session.get(GoogleConnection, owner.id)
    if not connection:
        return
    rows = await session.scalars(
        select(Calendar).where(
            Calendar.owner_id == owner.id, Calendar.account_id == connection.account_calendar_id
        )
    )
    if profile.personal:
        matches = [c for c in rows if normalized(c.title) == normalized(profile.personal)]
    else:
        matches = [
            c
            for c in rows
            if c.google_id == connection.account_calendar_id
            and c.available
            and c.access_role in ("owner", "writer")
        ]
    if len(matches) == 1:
        owner.default_calendar_id = matches[0].id


def explicit_choice(text, calendars, profile=LEGACY, default_id=None):
    value = normalized(text)
    exact = [c for c in calendars if normalized(c["title"]) == value]
    if len(exact) == 1:
        return exact[0]["id"]
    alias = None
    if re.search(r"\b(personal|персональн\w*|личн\w*)\b", value):
        if not profile.personal:
            return default_id if any(c["id"] == default_id for c in calendars) else None
        alias = profile.personal
    elif re.search(r"\b(work|рабоч\w*)\b", value):
        alias = profile.work
    elif re.search(r"\b(family|семейн\w*)\b", value):
        alias = profile.family
    if alias:
        found = [c for c in calendars if normalized(c["title"]) == alias]
        return found[0]["id"] if len(found) == 1 else None
    return None


def calendar_answer(parsed, text, calendars, profile=LEGACY, default_id=None):
    identifier = explicit_choice(text, calendars, profile, default_id)
    if identifier is None:
        return None
    result = clear_field_evidence(dict(parsed), "calendar")
    result["calendar_id"] = identifier
    result["field_evidence"].append(dict(field="calendar", source="explicit", excerpt=text[:160]))
    return result


def choose_calendar(parsed, context, calendars, default_id, profile=LEGACY):
    # A previously explicit unavailable ID must not be replaced by the fallback.
    if parsed.get("calendar_id") is None:
        explicit = explicit_choice(
            context.get("clarification", context.get("text", "")), calendars, profile, default_id
        )
        if explicit is not None:
            parsed["calendar_id"] = explicit
            parsed.setdefault("field_evidence", []).append(
                dict(field="calendar", source="explicit", excerpt="calendar alias")
            )
        elif not any(
            e["field"] == "calendar" and e["source"] in ("explicit", "conflict")
            for e in parsed.get("field_evidence", [])
        ):
            parsed["calendar_id"] = default_id
            parsed.setdefault("field_evidence", []).append(
                dict(field="calendar", source="default", excerpt="saved owner default")
            )
    selected = next((c for c in calendars if c["id"] == parsed.get("calendar_id")), None)
    if not selected:
        raise NeedsField("calendar", "calendar_unavailable")
    explicit = any(
        e["field"] == "calendar" and e["source"] == "explicit"
        for e in parsed.get("field_evidence", [])
    )
    if selected.get("section") == "view" and not explicit:
        raise NeedsField("calendar", "calendar")
