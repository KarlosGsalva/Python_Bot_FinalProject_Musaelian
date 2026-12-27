import asyncio
import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg.errors import InsufficientPrivilege
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from marketplace.db.engine import (
    check_database_connection,
    create_database_engine,
    create_session_factory,
)
from marketplace.db.settings import DatabaseSettings, migration_url_from_env

pytestmark = [pytest.mark.postgres, pytest.mark.postgis]


async def read_schema() -> tuple[str | None, set[str], bool]:
    engine = create_async_engine(migration_url_from_env(os.environ))
    try:
        async with engine.begin() as connection:
            identity = await connection.execute(
                text("SELECT current_database(), current_user")
            )
            assert identity.one() == ("marketplace_test", "marketplace_migrator")
            extension = await connection.execute(
                text(
                    "SELECT extowner::regrole::text, extnamespace::regnamespace::text, "
                    "extversion FROM pg_extension WHERE extname = 'postgis'"
                )
            )
            owner_role, schema, version = extension.one()
            assert (owner_role, schema) == ("postgres", "public")
            assert version.startswith("3.6.")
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
            tables = await connection.scalars(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'marketplace'")
            )
            has_spatial_index = await connection.scalar(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_indexes "
                    "WHERE schemaname = 'marketplace' "
                    "AND tablename = 'listings' "
                    "AND indexname = 'ix_listings_public_eligible_location'"
                    ")"
                )
            )
            return result.scalar_one_or_none(), set(tables), bool(has_spatial_index)
    finally:
        await engine.dispose()


@pytest.mark.usefixtures("database_settings")
def test_migration_round_trip() -> None:
    config = Config(Path(__file__).resolve().parents[2] / "alembic.ini")
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head == "0011"
    tables = {
        "alembic_version",
        "users",
        "user_legal_record_events",
        "direct_contact_disclosure_events",
        "administrative_access",
        "administrative_access_permissions",
        "permission_audit_records",
        "city_catalog",
        "listings",
        "listing_photos",
        "outbox_events",
        "listing_submissions",
        "listing_moderation_decisions",
        "listing_admin_audit_records",
    }
    command.upgrade(config, "head")
    assert asyncio.run(read_schema()) == (head, tables, True)
    command.downgrade(config, "0010")
    assert asyncio.run(read_schema()) == ("0010", tables, True)
    command.downgrade(config, "0009")
    assert asyncio.run(read_schema()) == ("0009", tables, True)
    command.downgrade(config, "0008")
    assert asyncio.run(read_schema()) == ("0008", tables, False)
    command.upgrade(config, "head")
    assert asyncio.run(read_schema()) == (head, tables, True)
    command.downgrade(config, "0007")
    assert asyncio.run(read_schema()) == (
        "0007",
        tables
        - {
            "listing_submissions",
            "listing_moderation_decisions",
            "listing_admin_audit_records",
        },
        False,
    )
    command.upgrade(config, "head")
    assert asyncio.run(read_schema()) == (head, tables, True)
    command.downgrade(config, "base")
    assert asyncio.run(read_schema()) == (None, {"alembic_version"}, False)
    command.upgrade(config, "head")
    assert asyncio.run(read_schema()) == (head, tables, True)


@pytest.mark.usefixtures("database_settings")
def test_migrator_can_use_postgis() -> None:
    asyncio.run(verify_migrator_access())


async def verify_migrator_access() -> None:
    engine = create_async_engine(migration_url_from_env(os.environ))
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("CREATE TABLE marketplace.spatial_probe (point public.geometry)")
            )
            x = await connection.scalar(
                text(
                    "INSERT INTO marketplace.spatial_probe VALUES (public.ST_Point(1, 2)) "
                    "RETURNING public.ST_X(point)"
                )
            )
            assert x == 1
            await connection.rollback()
        await verify_denied(engine, "CREATE TABLE public.forbidden (id integer)")
        await verify_denied(engine, "DROP EXTENSION postgis")
    finally:
        await engine.dispose()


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
            assert (
                await session.scalar(text("SELECT public.ST_X(public.ST_Point(1, 2))"))
                == 1
            )
        for statement in (
            "CREATE TABLE marketplace.forbidden (id integer)",
            "CREATE TABLE public.forbidden (id integer)",
            "CREATE TEMP TABLE forbidden (id integer)",
            "CREATE SCHEMA forbidden",
            "DROP EXTENSION postgis",
        ):
            await verify_denied(engine, statement)
    finally:
        await engine.dispose()


async def verify_denied(engine: AsyncEngine, statement: str) -> None:
    with pytest.raises(ProgrammingError) as error:
        async with engine.begin() as connection:
            await connection.execute(text(statement))
            pytest.fail("Unauthorized DDL unexpectedly succeeded")
    assert isinstance(error.value.orig, InsufficientPrivilege)
