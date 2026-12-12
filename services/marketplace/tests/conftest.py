import os

import pytest
from sqlalchemy import make_url

from marketplace.db.settings import DatabaseSettings, migration_url_from_env

RUNTIME = "MARKETPLACE_TEST_DATABASE_URL"
MIGRATION = "MARKETPLACE_TEST_MIGRATION_DATABASE_URL"


@pytest.fixture
def database_settings(monkeypatch: pytest.MonkeyPatch) -> DatabaseSettings:
    if RUNTIME not in os.environ or MIGRATION not in os.environ:
        pytest.skip("Both Marketplace test database URLs are required")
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
