import asyncio

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import Settings
from app.db import Base


def configure(connection):
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run():
    engine = create_async_engine(Settings().sql_url, poolclass=pool.NullPool, hide_parameters=True)
    async with engine.connect() as conn:
        await conn.exec_driver_sql("SET lock_timeout = '15s'")
        await conn.exec_driver_sql("SET statement_timeout = '90s'")
        await conn.commit()
        await conn.run_sync(configure)
    await engine.dispose()


asyncio.run(run())
