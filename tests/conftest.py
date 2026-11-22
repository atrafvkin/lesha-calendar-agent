import os
from uuid import uuid4

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import Settings
from app.db import Base, ensure_owner, make_database
from app.google import GoogleService
from app.parser import ParsedEvent
from app.security import Vault


@pytest.fixture
def settings():
    return Settings(
        database_url="postgresql://test:test@localhost/test",
        owner_telegram_id=1234,
        pending_enabled=False,  # Legacy scenario regressions; flow_c tests enable the new workflow.
        token_encryption_key=Fernet.generate_key().decode(),
        webhook_secret="x" * 40,
        public_base_url="https://calendar.example.com",
        google_client_id="test-client",
        google_client_secret="test-secret",
        _env_file=None,
    )


@pytest_asyncio.fixture
async def db(settings):
    raw = os.environ.get("TEST_DATABASE_URL")
    if not raw:
        pytest.skip("TEST_DATABASE_URL required for real PostgreSQL tests")
    url = make_url(raw).set(drivername="postgresql+psycopg")
    admin = create_async_engine(url, hide_parameters=True)
    schema = "test_" + uuid4().hex
    async with admin.begin() as conn:
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
    scoped = url.update_query_dict({"options": f"-c search_path={schema}"})
    settings.database_url = SecretStr(scoped.render_as_string(hide_password=False))
    engine, sessions = make_database(scoped)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with sessions.begin() as session:
        await ensure_owner(session, settings.owner_telegram_id)
    vault = Vault(settings.token_encryption_key.get_secret_value())
    yield sessions, GoogleService(settings, vault), vault, settings
    await engine.dispose()
    async with admin.begin() as conn:
        await conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    await admin.dispose()


@pytest.fixture
def proposal():
    return ParsedEvent(
        intent="single",
        summary="встреча",
        date="2026-11-21",
        date_precision="explicit",
        start_time="15:30",
        exact_start=True,
        end_date=None,
        end_time=None,
        duration_minutes=None,
        timezone=None,
        timezone_explicit=False,
        weekday=None,
        calendar_id=1,
        candidate_calendar_ids=[],
        location="",
        description="",
        missing_fields=[],
        ambiguities=[],
    ).model_dump()
