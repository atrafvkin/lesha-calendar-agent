"""Validated data contracts for future stages; no model calls or calendar writes."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.rules import UserRules


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1


class NormalizedRequest(Contract):
    request_id: UUID
    owner_id: int
    telegram_update_id: int
    source_kind: Literal["text", "forward", "voice", "image", "pdf", "url"]
    origin_kind: Literal["direct", "forward"] | None = None
    untrusted_text: str = ""
    attachment_refs: list[str] = Field(default_factory=list)
    received_at: AwareDatetime
    timezone_snapshot: str
    rules_version: str


class EventDraft(Contract):
    request_id: UUID
    revision: int = Field(ge=1)
    calendar_id: str | None = None
    summary: str = Field(min_length=1, max_length=1000)
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None
    all_day_start: date | None = None
    all_day_end_exclusive: date | None = None
    timezone: str
    timezone_source: Literal["explicit", "user_setting"]
    duration_source: Literal["explicit", "default", "unknown"]
    recurrence: list[str] = Field(default_factory=list)
    location: str = ""
    description: str = ""

    @model_validator(mode="after")
    def check_times(self):
        UserRules(timezone=self.timezone)
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("end must follow start")
        if self.all_day_start and self.starts_at:
            raise ValueError("timed and all-day forms are exclusive")
        if self.all_day_start and self.all_day_end_exclusive:
            if self.all_day_end_exclusive <= self.all_day_start:
                raise ValueError("all-day end is exclusive and must follow start")
        return self


class ParseResult(Contract):
    request_id: UUID
    status: Literal["ready", "needs_clarification", "unsupported"]
    draft: EventDraft | None = None
    missing_fields: list[str] = Field(default_factory=list)
    ambiguity_codes: list[str] = Field(default_factory=list)
    candidate_calendar_ids: list[str] = Field(default_factory=list)


class ClarificationState(Contract):
    request_id: UUID
    draft_revision: int
    awaiting_field: str
    question_template_id: str
    allowed_option_ids: list[str] = Field(default_factory=list)
    telegram_card_message_id: int
    expires_at: AwareDatetime | None = None


class ConflictResult(Contract):
    request_id: UUID
    draft_revision: int
    status: Literal["clear", "conflict", "unknown", "needs_policy"]
    checked_from: AwareDatetime
    checked_until: AwareDatetime
    conflicting_event_refs: list[str] = Field(default_factory=list)
    calendar_ids: list[str]
    checked_at: AwareDatetime


class WriteResult(Contract):
    operation_id: UUID
    request_id: UUID
    draft_revision: int
    status: Literal["pending", "succeeded", "retryable", "rejected", "uncertain"]
    calendar_id: str
    google_event_id: str | None = None
    error_code: str | None = None
    completed_at: datetime | None = None
