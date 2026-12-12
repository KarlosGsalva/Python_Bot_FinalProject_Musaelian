import asyncio
import os

from alembic import context
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine

from marketplace.db.settings import migration_url_from_env


def run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, version_table_schema="marketplace")
    with context.begin_transaction():
        if connection.scalar(text("SELECT current_user")) != "marketplace_migrator":
            raise ValueError(
                "Marketplace migrations require the marketplace_migrator role"
            )
        context.run_migrations()


async def migrate() -> None:
    engine = create_async_engine(
        migration_url_from_env(os.environ), hide_parameters=True
    )
    try:
        async with engine.connect() as connection:
            await connection.run_sync(run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("Marketplace migrations require a live database connection")
asyncio.run(migrate())
