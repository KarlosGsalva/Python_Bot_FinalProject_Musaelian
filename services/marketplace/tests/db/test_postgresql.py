import asyncio
import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from psycopg.errors import InsufficientPrivilege
from sqlalchemy import make_url, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from marketplace.db.engine import (
    check_database_connection,
    create_database_engine,
    create_session_factory,
)
from marketplace.db.settings import DatabaseSettings, migration_url_from_env

RUNTIME = "MARKETPLACE_TEST_DATABASE_URL"
MIGRATION = "MARKETPLACE_TEST_MIGRATION_DATABASE_URL"
pytestmark = pytest.mark.skipif(
    RUNTIME not in os.environ or MIGRATION not in os.environ,
    reason="Both Marketplace test database URLs are required",
)


@pytest.fixture
def database_settings(monkeypatch: pytest.MonkeyPatch) -> DatabaseSettings:
    settings = DatabaseSettings.from_env(
        {"MARKETPLACE_DATABASE_URL": os.environ[RUNTIME]}
    )
    monkeypatch.setenv("MARKETPLACE_MIGRATION_DATABASE_URL", os.environ[MIGRATION])
    runtime = make_url(settings.database_url)
    migration = make_url(migration_url_from_env(os.environ))
    for url, role in [
        (runtime, "marketplace_app"),
        (migration, "marketplace_migrator"),
    ]:
        if (
            url.host not in ("127.0.0.1", "localhost", "::1")
            or url.database != "marketplace_test"
            or url.username != role
            or url.query
            or (url.host, url.port) != (runtime.host, runtime.port)
        ):
            pytest.fail("Use matching local marketplace_test URLs with dedicated roles")
    return settings


async def read_revision() -> str | None:
    engine = create_async_engine(migration_url_from_env(os.environ))
    try:
        async with engine.begin() as connection:
            identity = await connection.execute(
                text("SELECT current_database(), current_user")
            )
            assert identity.one() == ("marketplace_test", "marketplace_migrator")
            owner = await connection.scalar(
                text(
                    "SELECT relowner::regrole::text FROM pg_class "
                    "WHERE oid = 'marketplace.alembic_version'::regclass"
                )
            )
            assert owner == "marketplace_migrator"
            result = await connection.execute(
                text("SELECT version_num FROM marketplace.alembic_version")
            )
            return result.scalar_one_or_none()
    finally:
        await engine.dispose()


@pytest.mark.usefixtures("database_settings")
def test_migration_round_trip() -> None:
    config = Config(Path(__file__).resolve().parents[2] / "alembic.ini")
    command.upgrade(config, "head")
    assert asyncio.run(read_revision()) == "0001"
    command.downgrade(config, "base")
    assert asyncio.run(read_revision()) is None
    command.upgrade(config, "head")
    assert asyncio.run(read_revision()) == "0001"


def test_runtime_access(database_settings: DatabaseSettings) -> None:
    asyncio.run(verify_runtime(database_settings))


async def verify_runtime(settings: DatabaseSettings) -> None:
    engine = create_database_engine(settings)
    try:
        await check_database_connection(engine)
        assert engine.dialect.driver == "psycopg"
        sessions = create_session_factory(engine)
        async with sessions.begin() as session:
            assert not session.sync_session.expire_on_commit
            identity = await session.execute(
                text("SELECT current_database(), current_user")
            )
            assert identity.one() == ("marketplace_test", "marketplace_app")
            assert await session.scalar(
                text("SELECT has_schema_privilege('marketplace', 'USAGE')")
            )
        await verify_ddl_denied(engine)
    finally:
        await engine.dispose()


async def verify_ddl_denied(engine: AsyncEngine) -> None:
    for statement in (
        "CREATE TABLE marketplace.forbidden (id integer)",
        "CREATE TABLE public.forbidden (id integer)",
        "CREATE TEMP TABLE forbidden (id integer)",
        "CREATE SCHEMA forbidden",
    ):
        with pytest.raises(ProgrammingError) as error:
            async with engine.begin() as connection:
                await connection.execute(text(statement))
                pytest.fail("Runtime DDL unexpectedly succeeded")
        assert isinstance(error.value.orig, InsufficientPrivilege)
