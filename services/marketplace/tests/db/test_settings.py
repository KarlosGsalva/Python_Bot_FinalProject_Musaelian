from dataclasses import FrozenInstanceError

import pytest

from marketplace.db.settings import DatabaseSettings, migration_url_from_env

RUNTIME = "MARKETPLACE_DATABASE_URL"
MIGRATION = "MARKETPLACE_MIGRATION_DATABASE_URL"
URL = "postgresql+psycopg://user:example%40value@localhost:5432/marketplace"


@pytest.mark.parametrize("key", [RUNTIME, MIGRATION])
@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "  ",
        "invalid",
        "postgresql://user:example@localhost/db",
        "postgresql+asyncpg://user:example@localhost/db",
        "postgresql+psycopg://",
        "postgresql+psycopg://localhost/db",
        "postgresql+psycopg://user:@localhost/db",
        "postgresql+psycopg://user:example@localhost",
        "postgresql+psycopg://user:example@/db",
        "postgresql+psycopg://user:example@localhost:example/db",
        "postgresql+psycopg://user:example@localhost:65536/db",
        "postgresql+psycopg://user:example@bad host/db",
    ],
)
def test_invalid_url_reports_only_setting_name(key: str, value: str | None) -> None:
    load = DatabaseSettings.from_env if key == RUNTIME else migration_url_from_env
    with pytest.raises(ValueError, match=key) as error:
        load({} if value is None else {key: value})
    assert "example" not in str(error.value)


def test_runtime_settings_are_immutable_and_private() -> None:
    settings = DatabaseSettings.from_env({RUNTIME: URL})
    assert settings.database_url == URL
    assert "user" not in repr(settings)
    assert "example" not in repr(settings)
    with pytest.raises(FrozenInstanceError):
        settings.__setattr__("database_url", "")


def test_migration_uses_only_its_own_setting() -> None:
    assert migration_url_from_env({MIGRATION: URL}) == URL
    with pytest.raises(ValueError, match=MIGRATION):
        migration_url_from_env({RUNTIME: URL})
