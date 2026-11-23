from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    select,
    text,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now():
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Owner(Base):
    __tablename__ = "owners"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    timezone: Mapped[str] = mapped_column(String(80), default="Europe/Moscow")
    default_duration_minutes: Mapped[int] = mapped_column(Integer, default=60)
    morning_time: Mapped[str] = mapped_column(String(5), default="07:00")
    rollover_time: Mapped[str] = mapped_column(String(5), server_default="23:55")
    conflict_policy: Mapped[str] = mapped_column(String(40), default="ask_before_create")
    active_request_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    default_calendar_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    edit_calendar_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    edit_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GoogleConnection(Base):
    __tablename__ = "google_connections"
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"), primary_key=True)
    status: Mapped[str] = mapped_column(String(30), default="not_connected")
    account_calendar_id: Mapped[str | None] = mapped_column(Text)
    access_cipher: Mapped[str | None] = mapped_column(Text)
    refresh_cipher: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    granted_scopes: Mapped[str] = mapped_column(Text, default="")
    last_error: Mapped[str | None] = mapped_column(String(40))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TaskAccess(Base):
    __tablename__ = "task_access"
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"), primary_key=True)
    account_id: Mapped[str] = mapped_column(Text, primary_key=True)
    refresh_cipher: Mapped[str] = mapped_column(Text)
    access_cipher: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lists_cipher: Mapped[str] = mapped_column(Text)
    menu_cipher: Mapped[str | None] = mapped_column(Text)
    write_granted: Mapped[bool] = mapped_column(Boolean, default=False)
    rollover_enabled: Mapped[bool] = mapped_column(Boolean, default=False)


class Calendar(Base):
    __tablename__ = "calendars"
    __table_args__ = (UniqueConstraint("owner_id", "account_id", "google_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"), index=True)
    account_id: Mapped[str] = mapped_column(Text)
    google_id: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    access_role: Mapped[str] = mapped_column(String(30))
    google_description: Mapped[str] = mapped_column(Text, default="")
    section: Mapped[str] = mapped_column(String(30), default="unconfigured")
    busy: Mapped[bool] = mapped_column(Boolean, default=False)
    notify_changes: Mapped[bool] = mapped_column(Boolean, default=False)
    purpose: Mapped[str] = mapped_column(String(300), default="")
    available: Mapped[bool] = mapped_column(Boolean, default=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class OAuthState(Base):
    __tablename__ = "oauth_states"
    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"))
    verifier_cipher: Mapped[str] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(String(12), server_default="calendar")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TelegramUpdate(Base):
    __tablename__ = "telegram_updates"
    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"))
    status: Mapped[str] = mapped_column(String(20), default="prepared")
    response_cipher: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_message_id: Mapped[int | None] = mapped_column(BigInteger)


class EventRequest(Base):
    __tablename__ = "event_requests"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"), index=True)
    update_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default="parsing")
    awaiting_field: Mapped[str | None] = mapped_column(String(30))
    payload_cipher: Mapped[str] = mapped_column(Text)
    parse_calls: Mapped[int] = mapped_column(Integer, default=0)
    card_message_id: Mapped[int | None] = mapped_column(BigInteger)
    card_version: Mapped[int] = mapped_column(Integer, default=1)
    delivered_version: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class DraftRevision(Base):
    __tablename__ = "draft_revisions"
    request_id: Mapped[str] = mapped_column(ForeignKey("event_requests.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    payload_cipher: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class WriteOperation(Base):
    __tablename__ = "write_operations"
    request_id: Mapped[str] = mapped_column(ForeignKey("event_requests.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer)
    event_id: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    payload_cipher: Mapped[str] = mapped_column(Text)
    result_cipher: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class EventJob(Base):
    __tablename__ = "event_jobs"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    request_id: Mapped[str | None] = mapped_column(ForeignKey("event_requests.id"), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    kind: Mapped[str] = mapped_column(String(20))
    payload_cipher: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(32))
    last_error: Mapped[str | None] = mapped_column(String(40))


class ImageGroup(Base):
    __tablename__ = "image_groups"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_id: Mapped[str] = mapped_column(ForeignKey("event_requests.id"), index=True)
    batch_index: Mapped[int] = mapped_column(Integer)


def make_database(url):
    engine = create_async_engine(
        url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=2,
        connect_args={"connect_timeout": 5},
        hide_parameters=True,
    )
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def lock_owner(session, owner_id):
    # Same lock order across webhook, OAuth callback and refresh; works across replicas.
    await session.execute(text("SELECT pg_advisory_xact_lock(:owner)"), {"owner": owner_id})


async def ensure_owner(session, owner_id):
    from sqlalchemy.dialects.postgresql import insert

    await session.execute(insert(Owner).values(id=owner_id).on_conflict_do_nothing())
    return await session.get(Owner, owner_id)


async def bind_instance_owner(session, owner_id):
    # One database-wide startup lock. Private Telegram owner locks use positive IDs.
    await session.execute(text("SELECT pg_advisory_xact_lock(-1)"))
    if await session.scalar(select(Owner.id).where(Owner.id != owner_id).limit(1)):
        raise RuntimeError("database belongs to a different owner")
    return await ensure_owner(session, owner_id)


class ScheduleState(Base):
    __tablename__ = "schedule_states"
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"), primary_key=True)
    payload_cipher: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class UnreadItem(Base):
    __tablename__ = "unread_items"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("owners.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    request_id: Mapped[str | None] = mapped_column(ForeignKey("event_requests.id"))
    payload_cipher: Mapped[str] = mapped_column(Text)
    delivery: Mapped[str] = mapped_column(String(20), default="prepared")
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class CalendarMutation(Base):
    __tablename__ = "calendar_mutations"
    __table_args__ = (UniqueConstraint("request_id", "revision"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    request_id: Mapped[str] = mapped_column(ForeignKey("event_requests.id"), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(30), default="prepared")
    payload_cipher: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
