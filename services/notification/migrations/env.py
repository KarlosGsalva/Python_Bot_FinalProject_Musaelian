"""Notification Alembic migration environment."""

import asyncio
import os

from alembic import context
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

from notification.db.settings import notification_migration_url_from_env


def run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, version_table_schema="notification")
    with context.begin_transaction():
        if connection.scalar(text("SELECT current_user")) != "notification_migrator":
            raise ValueError(
                "Notification migrations require the notification_migrator role"
            )
        context.run_migrations()


async def migrate() -> None:
    engine = create_async_engine(
        notification_migration_url_from_env(os.environ), hide_parameters=True
    )
    try:
        async with engine.connect() as connection:
            await connection.run_sync(run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("Notification migrations require a live database connection")
asyncio.run(migrate())
