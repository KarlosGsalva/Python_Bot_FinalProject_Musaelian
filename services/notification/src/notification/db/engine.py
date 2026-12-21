"""Async SQLAlchemy 2 engine and session factory for Notification."""

import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from notification.db.settings import (
    NotificationDatabaseSettings,
    reject_inherited_pg_env,
)


def create_notification_database_engine(
    settings: NotificationDatabaseSettings,
) -> AsyncEngine:
    if not isinstance(settings, NotificationDatabaseSettings):
        raise TypeError("Expected NotificationDatabaseSettings")
    reject_inherited_pg_env(os.environ)
    return create_async_engine(settings.database_url, hide_parameters=True)


def create_notification_session_factory(
    engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def check_notification_database_connection(engine: AsyncEngine) -> None:
    """Run a round trip and propagate connection or query failures."""
    async with engine.begin() as connection:
        await connection.execute(text("SELECT 1"))
