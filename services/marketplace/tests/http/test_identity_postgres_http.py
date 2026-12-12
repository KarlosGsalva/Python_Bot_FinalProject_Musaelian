"""Identity entry against the disposable Marketplace database, independent of Redis."""

import os
from asyncio import run
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine

from marketplace.db.engine import (
    check_database_connection,
    create_database_engine,
    create_session_factory,
)
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.http.app import create_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.permissions import ALL_ADMIN_PERMISSIONS
from marketplace.identity.domain.values import TelegramUserId, UserId
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork

pytestmark = pytest.mark.postgres
ENTER = "/api/v1/identity/enter"
REGISTER = "/api/v1/identity/register"
ME = "/api/v1/identity/me"
USERNAME = "X-Actor-Telegram-Username"
BODY = {
    "display_name": "Ada",
    "accepted_terms_version": "terms",
    "acknowledged_privacy_notice_version": "privacy",
}


async def exercise_profile(client: httpx.AsyncClient) -> None:
    expected: dict[str, object] = BODY | {
        "user_id": str(UUID(int=1)),
        "telegram_username": "updated",
        "phone": None,
        "email": None,
        "registration_state": "REGISTERED_CURRENT",
        "direct_contact_disclosure": None,
    }
    initial = await client.get(ME)
    assert initial.status_code == 200 and initial.json() == expected

    async def verify(response: httpx.Response) -> None:
        assert response.status_code == 200 and response.json() == expected
        fresh = await client.get(ME)
        assert fresh.status_code == 200 and fresh.json() == expected

    changes = {
        "display_name": "New",
        "phone": "+12025550123",
        "email": "a@example.test",
    }
    expected.update(changes)
    await verify(await client.patch(f"{ME}/profile", json=changes))
    for action in ("GRANTED", "WITHDRAWN"):
        event = {"action": action, "version": "v1"}
        expected["direct_contact_disclosure"] = event
        await verify(await client.post(f"{ME}/direct-contact-disclosure", json=event))
    for version, state in [
        (None, "REGISTERED_REQUIRES_LEGAL_RECORDS"),
        ("terms", "REGISTERED_CURRENT"),
    ]:
        record = {"accepted_terms_version": version}
        expected.update(record, registration_state=state)
        await verify(await client.put(f"{ME}/legal-records", json=record))


async def exercise(engine: AsyncEngine) -> None:
    factory = partial(PostgresIdentityUnitOfWork, create_session_factory(engine))
    service = IdentityService(
        factory,
        user_id_factory=lambda: UserId(UUID(int=1)),
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    app = create_app(
        settings=MarketplaceHttpSettings(
            "test", RequiredLegalVersions("terms", "privacy")
        ),
        identity_service=service,
        uow_factory=factory,
        readiness_check=lambda: check_database_connection(engine),
    )
    async with httpx.AsyncClient(
        base_url="http://test",
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        headers={"Authorization": "Bearer test", "X-Actor-Telegram-User-Id": "42"},
    ) as client:
        ready = await client.get("/readyz")
        assert ready.status_code == 200 and ready.json() == {"status": "ready"}
        assert (await client.post(ENTER)).json() == {
            "state": "UNREGISTERED",
            "user": None,
        }
        result = await client.post(REGISTER, json=BODY)
        assert result.status_code == 201
        summary = result.json()
        assert summary == {
            "display_name": "Ada",
            "user_id": str(UUID(int=1)),
            "telegram_username": None,
            "is_super_moderator": False,
            "permissions": [],
        }
        duplicate = await client.post(REGISTER, json=BODY)
        assert duplicate.status_code == 409
        assert duplicate.json()["error"]["code"] == "DUPLICATE_REGISTRATION"
        await SuperModeratorBootstrapService(
            factory, owner_telegram_user_id=TelegramUserId(42)
        ).bootstrap()
        response = await client.post(ENTER, headers={USERNAME: "@updated"}, json={})
        assert response.status_code == 200
        assert response.json() == {
            "state": "REGISTERED_CURRENT",
            "user": summary
            | {
                "telegram_username": "updated",
                "is_super_moderator": True,
                "permissions": sorted(p.name for p in ALL_ADMIN_PERMISSIONS),
            },
        }
        await exercise_profile(client)
        async with factory() as uow:
            saved = await uow.identities.get_by_telegram_user_id(TelegramUserId(42))
            assert saved and saved.telegram_identity.telegram_username == "updated"
            assert [r.version for r in saved.past_terms_acceptances] == ["terms"]
            assert [r.action.name for r in saved.direct_contact_disclosure_history] == [
                "GRANTED",
                "WITHDRAWN",
            ]


async def run_database(settings: DatabaseSettings) -> None:
    engine = create_database_engine(settings)
    try:
        await exercise(engine)
    finally:
        await engine.dispose()


def test_postgres_entry(database_settings: DatabaseSettings) -> None:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    migrator = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    cleanup = text(
        "TRUNCATE marketplace.permission_audit_records, "
        "marketplace.administrative_access_permissions, marketplace.administrative_access, "
        "marketplace.direct_contact_disclosure_events, "
        "marketplace.user_legal_record_events, marketplace.users"
    )
    try:
        with migrator.begin() as connection:
            connection.execute(cleanup)
        try:
            run(run_database(database_settings))
        finally:
            with migrator.begin() as connection:
                connection.execute(cleanup)
    finally:
        migrator.dispose()
