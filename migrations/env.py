import asyncio

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import Settings
from app.db import Base


def configure(connection):
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run():
    settings = Settings()
    engine = create_async_engine(settings.sql_url, poolclass=pool.NullPool, hide_parameters=True)
    async with engine.connect() as conn:
        await conn.exec_driver_sql("SET lock_timeout = '15s'")
        await conn.exec_driver_sql("SET statement_timeout = '90s'")
        if await conn.scalar(text("select to_regclass('owners')")):
            mismatched = await conn.scalar(
                text("select exists(select 1 from owners where id <> :owner)"),
                {"owner": settings.owner_telegram_id},
            )
            if mismatched:
                raise RuntimeError("database belongs to a different owner")
        await conn.commit()
        await conn.run_sync(configure)
    await engine.dispose()


asyncio.run(run())
