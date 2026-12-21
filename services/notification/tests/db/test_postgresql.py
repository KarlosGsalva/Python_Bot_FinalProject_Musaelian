"""Real PostgreSQL provisioning, migration, and isolation tests for Notification."""

import asyncio
import os
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg.errors import InsufficientPrivilege
from sqlalchemy import make_url, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from notification.db.engine import (
    check_notification_database_connection,
    create_notification_database_engine,
    create_notification_session_factory,
)
from notification.db.settings import (
    NotificationDatabaseSettings,
    notification_migration_url_from_env,
)

pytestmark = pytest.mark.postgres
HEAD = ("0003", {"alembic_version", "delivery_jobs", "delivery_attempts"})
IMMUTABLE = {
    "delivery_jobs": (
        "job_id",
        "source_event_id",
        "source_event_type",
        "category",
        "recipient_user_id",
        "target_entity_id",
        "content_version",
        "occurred_at",
        "correlation_id",
        "accepted_at",
    ),
    "delivery_attempts": (
        "attempt_id",
        "job_id",
        "attempt_number",
        "channel",
        "destination_id",
        "started_at",
    ),
}


async def _read_schema() -> tuple[str | None, set[str]]:
    engine = create_async_engine(
        notification_migration_url_from_env(os.environ), hide_parameters=True
    )
    try:
        async with engine.begin() as connection:
            identity = await connection.execute(
                text("SELECT current_database(), current_user")
            )
            assert identity.one() == ("notification_test", "notification_migrator")
            assert not await connection.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'postgis')"
                )
            )
            owners = await connection.scalars(
                text(
                    "SELECT relowner::regrole::text FROM pg_class "
                    "WHERE relnamespace = 'notification'::regnamespace"
                )
            )
            assert set(owners) == {"notification_migrator"}
            version = await connection.scalar(
                text("SELECT version_num FROM notification.alembic_version")
            )
            tables = await connection.scalars(
                text(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'notification'"
                )
            )
            return version, set(tables)
    finally:
        await engine.dispose()


async def _dev_database_table_count(migration_url: str) -> int:
    dev_url = make_url(migration_url).set(database="notification")
    engine = create_async_engine(dev_url, hide_parameters=True)
    try:
        async with engine.begin() as connection:
            count = await connection.scalar(
                text(
                    "SELECT count(*) FROM pg_catalog.pg_tables "
                    "WHERE schemaname = 'notification'"
                )
            )
            assert type(count) is int
            return count
    finally:
        await engine.dispose()


def test_migration_round_trip_and_guards(
    notification_database_settings: NotificationDatabaseSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(Path(__file__).resolve().parents[2] / "alembic.ini")
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head == "0003"

    command.upgrade(config, "head")
    assert asyncio.run(_read_schema()) == HEAD
    command.downgrade(config, "0001")
    assert asyncio.run(_read_schema()) == ("0001", {"alembic_version"})
    command.upgrade(config, "0002")
    assert asyncio.run(_read_schema()) == ("0002", HEAD[1])
    command.upgrade(config, "0003")
    assert asyncio.run(_read_schema()) == HEAD
    command.downgrade(config, "0002")
    assert asyncio.run(_read_schema()) == ("0002", HEAD[1])
    command.downgrade(config, "0001")
    assert asyncio.run(_read_schema()) == ("0001", {"alembic_version"})
    command.downgrade(config, "base")
    assert asyncio.run(_read_schema()) == (None, {"alembic_version"})
    command.upgrade(config, "head")
    assert asyncio.run(_read_schema()) == HEAD

    with pytest.raises(RuntimeError, match="live database connection"):
        command.upgrade(config, "head", sql=True)

    migration_url = notification_migration_url_from_env(os.environ)
    assert asyncio.run(_dev_database_table_count(migration_url)) == 0

    monkeypatch.setenv(
        "NOTIFICATION_MIGRATION_DATABASE_URL",
        notification_database_settings.database_url,
    )
    with pytest.raises(ValueError) as error:
        command.upgrade(config, "head")
    assert str(error.value) == "NOTIFICATION_MIGRATION_DATABASE_URL"


def test_live_alembic_role_guard_rejects_runtime_role(
    notification_database_settings: NotificationDatabaseSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(Path(__file__).resolve().parents[2] / "alembic.ini")
    command.upgrade(config, "head")
    assert asyncio.run(_read_schema()) == HEAD

    with monkeypatch.context() as override:
        override.setattr(
            "notification.db.settings.notification_migration_url_from_env",
            lambda _env: notification_database_settings.database_url,
        )
        with pytest.raises(ValueError, match="notification_migrator"):
            command.downgrade(config, "base")

    assert asyncio.run(_read_schema()) == HEAD


async def _assert_insufficient_privilege(
    engine: AsyncEngine, statement: str, *, autocommit: bool = False
) -> None:
    with pytest.raises(ProgrammingError) as error:
        if autocommit:
            async with engine.connect() as connection:
                autocommit_conn = await connection.execution_options(
                    isolation_level="AUTOCOMMIT"
                )
                await autocommit_conn.execute(text(statement))
                pytest.fail(f"Statement unexpectedly succeeded: {statement}")
        else:
            async with engine.begin() as connection:
                await connection.execute(text(statement))
                pytest.fail(f"Statement unexpectedly succeeded: {statement}")
    assert isinstance(error.value.orig, InsufficientPrivilege)


async def _verify_runtime_and_least_privilege(
    settings: NotificationDatabaseSettings,
) -> None:
    app_engine = create_notification_database_engine(settings)
    mig_engine = create_async_engine(
        notification_migration_url_from_env(os.environ), hide_parameters=True
    )
    try:
        await check_notification_database_connection(app_engine)
        assert app_engine.dialect.driver == "psycopg"
        sessions = create_notification_session_factory(app_engine)
        async with sessions.begin() as session:
            assert not session.sync_session.expire_on_commit
            identity = await session.execute(
                text("SELECT current_database(), current_user")
            )
            assert identity.one() == ("notification_test", "notification_app")
            assert await session.scalar(
                text("SELECT has_schema_privilege('notification', 'USAGE')")
            )
            assert not await session.scalar(
                text("SELECT has_schema_privilege('notification', 'CREATE')")
            )

        for table, columns in IMMUTABLE.items():
            await _assert_insufficient_privilege(
                app_engine, f"DELETE FROM notification.{table}"
            )
            await _assert_insufficient_privilege(
                app_engine, f"TRUNCATE notification.{table}"
            )
            for column in columns:
                await _assert_insufficient_privilege(
                    app_engine, f"UPDATE notification.{table} SET {column} = {column}"
                )
        for statement in (
            "CREATE TABLE notification.forbidden (id integer)",
            "CREATE TABLE public.forbidden (id integer)",
            "CREATE TEMP TABLE forbidden (id integer)",
            "CREATE SCHEMA forbidden",
            "SELECT version_num FROM notification.alembic_version",
            "DELETE FROM notification.alembic_version",
            "CREATE ROLE forbidden_role",
        ):
            await _assert_insufficient_privilege(app_engine, statement)
        await _assert_insufficient_privilege(
            app_engine, "CREATE DATABASE forbidden_db", autocommit=True
        )
        await _assert_insufficient_privilege(mig_engine, "CREATE ROLE forbidden_role")
        await _assert_insufficient_privilege(
            mig_engine, "CREATE DATABASE forbidden_db", autocommit=True
        )
    finally:
        await app_engine.dispose()
        await mig_engine.dispose()


def test_runtime_access_and_least_privilege(
    notification_database_settings: NotificationDatabaseSettings,
) -> None:
    config = Config(Path(__file__).resolve().parents[2] / "alembic.ini")
    command.upgrade(config, "head")
    asyncio.run(_verify_runtime_and_least_privilege(notification_database_settings))


async def _verify_foreign_database_denied(url_text: str, role: str) -> None:
    parsed = make_url(url_text)
    engine = create_async_engine(url_text, hide_parameters=True)
    try:
        async with engine.begin() as connection:
            for foreign_db in ("postgres", "template1"):
                allowed = await connection.scalar(
                    text("SELECT has_database_privilege(:role, :db, 'CONNECT')"),
                    {"role": role, "db": foreign_db},
                )
                assert allowed is False
    finally:
        await engine.dispose()

    for foreign_db in ("postgres", "template1"):
        with pytest.raises(psycopg.OperationalError) as error:
            conn = await psycopg.AsyncConnection.connect(
                host=parsed.host,
                port=parsed.port,
                user=parsed.username,
                password=parsed.password,
                dbname=foreign_db,
            )
            await conn.close()
            pytest.fail(f"Unexpectedly connected as {role} to {foreign_db}")
        message = str(error.value).lower()
        assert "permission denied for database" in message
        assert foreign_db in message
        assert "password authentication failed" not in message
        assert "connection refused" not in message


def test_foreign_database_access_denied(
    notification_database_settings: NotificationDatabaseSettings,
) -> None:
    migration_url = notification_migration_url_from_env(os.environ)

    async def check() -> None:
        await _verify_foreign_database_denied(
            notification_database_settings.database_url, "notification_app"
        )
        await _verify_foreign_database_denied(migration_url, "notification_migrator")

    asyncio.run(check())
