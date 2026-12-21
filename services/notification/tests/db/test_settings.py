"""Behavioral tests for Notification PostgreSQL settings and test isolation."""

from dataclasses import FrozenInstanceError
from pathlib import Path
from runpy import run_path
from typing import Any

import pytest
from psycopg import pq

from notification.db.engine import create_notification_database_engine
from notification.db.settings import (
    LIBPQ_ENV_VARS,
    NotificationDatabaseSettings,
    notification_migration_url_from_env,
)

RUNTIME = "NOTIFICATION_DATABASE_URL"
MIGRATION = "NOTIFICATION_MIGRATION_DATABASE_URL"
APP_DEV_URL = (
    "postgresql+psycopg://notification_app:example%40value@127.0.0.1:5433/notification"
)
APP_TEST_URL = (
    "postgresql+psycopg://notification_app:example%40value%3A1%2F2%25@127.0.0.1:5433/"
    "notification_test"
)
MIGRATOR_DEV_URL = (
    "postgresql+psycopg://notification_migrator:example%40value@127.0.0.1:5433/"
    "notification"
)
MIGRATOR_TEST_URL = (
    "postgresql+psycopg://notification_migrator:example%40value%3A1%2F2%25@"
    "127.0.0.1:5433/notification_test"
)

_CONFTEST = run_path(str(Path(__file__).resolve().parents[1] / "conftest.py"))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (RUNTIME, None),
        (MIGRATION, None),
        (RUNTIME, ""),
        (MIGRATION, ""),
        (RUNTIME, "  "),
        (MIGRATION, "  "),
        (RUNTIME, "invalid"),
        (MIGRATION, "invalid"),
        (RUNTIME, "postgresql://notification_app:example@127.0.0.1/notification"),
        (
            RUNTIME,
            "postgresql+asyncpg://notification_app:example@127.0.0.1/notification",
        ),
        (RUNTIME, "postgresql+psycopg://"),
        (RUNTIME, "postgresql+psycopg://127.0.0.1/notification"),
        (RUNTIME, "postgresql+psycopg://notification_app:@127.0.0.1/notification"),
        (RUNTIME, "postgresql+psycopg://notification_app:example@127.0.0.1"),
        (RUNTIME, "postgresql+psycopg://notification_app:example@/notification"),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@127.0.0.1:example/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@127.0.0.1:0/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@127.0.0.1:65536/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@bad host/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@127.0.0.1:5433/notification\n",
        ),
        # Encoded whitespace, C0/C1 control characters in both roles
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:ex%20ample@127.0.0.1:5433/notification",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:ex%20ample@127.0.0.1:5433/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:ex%0Aample@127.0.0.1:5433/notification",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:ex%0Aample@127.0.0.1:5433/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:ex%00ample@127.0.0.1:5433/notification",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:ex%00ample@127.0.0.1:5433/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:a\x81b@127.0.0.1:5433/notification",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:a\x81b@127.0.0.1:5433/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:a%81b@127.0.0.1:5433/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:a%C2%81b@127.0.0.1:5433/notification",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:a%C2%A0b@127.0.0.1:5433/notification",
        ),
        # Percent-encoded whitespace and control characters in hostnames for both roles
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@local%20host:5433/notification",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:example@local%20host:5433/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@local%0Ahost:5433/notification",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:example@local%0Ahost:5433/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@local%00host:5433/notification",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:example@local%00host:5433/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@local%C2%81host:5433/notification",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:example@local%C2%81host:5433/notification",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@local%81host:5433/notification",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:example@local%81host:5433/notification",
        ),
        # Query parameters and fragments
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@127.0.0.1:5433/notification?user=postgres",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@127.0.0.1:5433/notification?",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@127.0.0.1:5433/notification#frag",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:example@127.0.0.1:5433/notification?options=-crole=postgres",
        ),
        # Cross-role and administrative credential separation
        (RUNTIME, MIGRATOR_DEV_URL),
        (RUNTIME, "postgresql+psycopg://postgres:example@127.0.0.1:5433/notification"),
        (
            RUNTIME,
            "postgresql+psycopg://marketplace_app:example@127.0.0.1:5433/notification",
        ),
        (MIGRATION, APP_DEV_URL),
        (
            MIGRATION,
            "postgresql+psycopg://postgres:example@127.0.0.1:5433/notification",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://marketplace_migrator:example@127.0.0.1:5433/notification",
        ),
        # Disallowed foreign database names
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@127.0.0.1:5433/postgres",
        ),
        (
            RUNTIME,
            "postgresql+psycopg://notification_app:example@127.0.0.1:5433/marketplace",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:example@127.0.0.1:5433/postgres",
        ),
        (
            MIGRATION,
            "postgresql+psycopg://notification_migrator:example@127.0.0.1:5433/marketplace_test",
        ),
    ],
)
def test_invalid_url_reports_only_setting_name(key: str, value: str | None) -> None:
    load = (
        NotificationDatabaseSettings.from_env
        if key == RUNTIME
        else notification_migration_url_from_env
    )
    with pytest.raises(ValueError) as error:
        load({} if value is None else {key: value})
    assert str(error.value) == key


@pytest.mark.parametrize("url", [APP_DEV_URL, APP_TEST_URL])
def test_runtime_settings_are_immutable_and_private(url: str) -> None:
    settings = NotificationDatabaseSettings.from_env({RUNTIME: url})
    assert settings.database_url == url
    assert "notification_app" not in repr(settings)
    assert "example" not in repr(settings)
    with pytest.raises(FrozenInstanceError):
        settings.__setattr__("database_url", "")


@pytest.mark.parametrize("url", [MIGRATOR_DEV_URL, MIGRATOR_TEST_URL])
def test_migration_uses_only_its_own_setting(url: str) -> None:
    assert notification_migration_url_from_env({MIGRATION: url}) == url
    with pytest.raises(ValueError) as error:
        notification_migration_url_from_env({RUNTIME: APP_DEV_URL})
    assert str(error.value) == MIGRATION


def test_direct_runtime_settings_and_engine_type_validation() -> None:
    with pytest.raises(ValueError) as error:
        NotificationDatabaseSettings(MIGRATOR_DEV_URL)
    assert str(error.value) == RUNTIME
    bad_settings: Any = APP_DEV_URL
    with pytest.raises(TypeError):
        create_notification_database_engine(bad_settings)


@pytest.mark.parametrize(
    ("pg_var", "pg_value"),
    [
        ("PGHOSTADDR", "192.0.2.10"),
        ("PGSERVICE", "forbidden-service"),
        ("PGSERVICEFILE", "/tmp/pg_service.conf"),
        ("PGOPTIONS", "-crole=postgres"),
        ("PGHOST", "192.0.2.10"),
    ],
)
def test_settings_reject_inherited_pg_routing_variables(
    pg_var: str, pg_value: str
) -> None:
    with pytest.raises(ValueError) as runtime_err:
        NotificationDatabaseSettings.from_env({RUNTIME: APP_DEV_URL, pg_var: pg_value})
    assert str(runtime_err.value) == pg_var

    with pytest.raises(ValueError) as migration_err:
        notification_migration_url_from_env(
            {MIGRATION: MIGRATOR_DEV_URL, pg_var: pg_value}
        )
    assert str(migration_err.value) == pg_var


def test_disposable_fixture_isolates_inherited_pg_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOTIFICATION_TEST_DATABASE_URL", APP_TEST_URL)
    monkeypatch.setenv("NOTIFICATION_TEST_MIGRATION_DATABASE_URL", MIGRATOR_TEST_URL)
    monkeypatch.setenv("PGHOSTADDR", "192.0.2.10")
    monkeypatch.setenv("PGSERVICE", "forbidden-service")
    monkeypatch.setenv("PGSERVICEFILE", "/tmp/pg_service.conf")
    monkeypatch.setenv("PGOPTIONS", "-crole=postgres")

    # Confirm libpq would otherwise inherit PGHOSTADDR / PGSERVICE before isolation
    before = {
        opt.keyword.decode(): (opt.val.decode() if opt.val else None)
        for opt in pq.Conninfo.get_defaults()
    }
    assert before["hostaddr"] == "192.0.2.10"
    assert before["service"] == "forbidden-service"

    load_fixture = _CONFTEST["load_notification_test_settings"]
    settings = load_fixture(monkeypatch)
    assert settings.database_url == APP_TEST_URL

    after = {
        opt.keyword.decode(): (opt.val.decode() if opt.val else None)
        for opt in pq.Conninfo.get_defaults()
    }
    assert after["hostaddr"] is None
    assert after["service"] is None
    assert after["options"] is None


@pytest.mark.parametrize(
    ("pg_var", "pg_value"),
    [
        ("PGHOSTADDR", "192.0.2.10"),
        ("PGSERVICE", "forbidden-service"),
        ("PGOPTIONS", "-crole=postgres"),
    ],
)
def test_runtime_engine_rejects_process_level_pg_overrides(
    monkeypatch: pytest.MonkeyPatch, pg_var: str, pg_value: str
) -> None:
    for var in LIBPQ_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv(pg_var, pg_value)
    direct = NotificationDatabaseSettings(APP_DEV_URL)
    filtered = NotificationDatabaseSettings.from_env({RUNTIME: APP_DEV_URL})
    for settings in (direct, filtered):
        with pytest.raises(ValueError) as error:
            create_notification_database_engine(settings)
        assert str(error.value) == pg_var
