"""Shared fixtures for isolated Notification PostgreSQL integration tests."""

import os

import pytest
from sqlalchemy import make_url

from notification.db.settings import (
    LIBPQ_ENV_VARS,
    NotificationDatabaseSettings,
    notification_migration_url_from_env,
)

RUNTIME = "NOTIFICATION_TEST_DATABASE_URL"
MIGRATION = "NOTIFICATION_TEST_MIGRATION_DATABASE_URL"
_LOOPBACK = ("127.0.0.1", "localhost", "::1")


def load_notification_test_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> NotificationDatabaseSettings:
    for var in LIBPQ_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    if RUNTIME not in os.environ or MIGRATION not in os.environ:
        pytest.skip("Both Notification test database URLs are required")
    settings = NotificationDatabaseSettings.from_env(
        {"NOTIFICATION_DATABASE_URL": os.environ[RUNTIME]}
    )
    migration_url = notification_migration_url_from_env(
        {"NOTIFICATION_MIGRATION_DATABASE_URL": os.environ[MIGRATION]}
    )
    runtime = make_url(settings.database_url)
    migration = make_url(migration_url)
    for url, role in [
        (runtime, "notification_app"),
        (migration, "notification_migrator"),
    ]:
        if (
            url.host not in _LOOPBACK
            or url.database != "notification_test"
            or url.username != role
            or url.query
            or (url.host, url.port) != (runtime.host, runtime.port)
        ):
            pytest.fail(
                "Use matching local notification_test URLs with dedicated roles"
            )
    monkeypatch.setenv("NOTIFICATION_MIGRATION_DATABASE_URL", migration_url)
    monkeypatch.delenv("NOTIFICATION_DATABASE_URL", raising=False)
    return settings


@pytest.fixture
def notification_database_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> NotificationDatabaseSettings:
    return load_notification_test_settings(monkeypatch)
