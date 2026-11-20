from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator


class Section(StrEnum):
    UNCONFIGURED = "unconfigured"
    MINE = "mine"
    OLYA = "olya"
    HOUSEHOLD = "household"
    VIEW = "view"


class UserRules(BaseModel):
    timezone: str = "Europe/Moscow"
    default_duration_minutes: int = Field(default=60, ge=1, le=1440)
    morning_time: str = Field(default="07:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    conflict_policy: str = Field(default="ask_before_create", pattern="^ask_before_create$")

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("unknown iana timezone") from exc
        return value


# Stage 2 parser exists, but the Telegram flow and writes are not enabled yet.
EVENT_CREATION_ENABLED = False
DIGEST_ENABLED = False
CHANGE_NOTIFICATIONS_ENABLED = False
