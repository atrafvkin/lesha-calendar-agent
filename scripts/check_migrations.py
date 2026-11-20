"""Run only against the explicit test database, in a throwaway schema."""

import os
import subprocess
from uuid import uuid4

import psycopg
from cryptography.fernet import Fernet
from sqlalchemy.engine import make_url

url = os.environ["TEST_DATABASE_URL"]
schema = "migration_" + uuid4().hex
with psycopg.connect(url, autocommit=True) as connection:
    connection.execute(f"CREATE SCHEMA {schema}")
    scoped = make_url(url).update_query_dict({"options": f"-c search_path={schema}"})
    env = dict(
        os.environ,
        DATABASE_URL=scoped.render_as_string(hide_password=False),
        OWNER_TELEGRAM_ID="1234",
        TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        WEBHOOK_SECRET="x" * 40,
        PUBLIC_BASE_URL="https://calendar.example.com",
    )
    try:
        for args in (["upgrade", "head"], ["upgrade", "head"], ["check"]):
            subprocess.run(["alembic", *args], env=env, check=True)
        print("migration upgrade, rerun, schema comparison passed")
    finally:
        connection.execute(f"DROP SCHEMA {schema} CASCADE")
