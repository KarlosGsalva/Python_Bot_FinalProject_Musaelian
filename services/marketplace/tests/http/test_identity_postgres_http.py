"""Marketplace HTTP operations against disposable PostgreSQL, independent of Redis."""

import logging
import os
from asyncio import gather, run
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from functools import partial
from itertools import count
from pathlib import Path
from runpy import run_path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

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
from marketplace.http.app import create_app, create_runtime_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.permissions import ALL_ADMIN_PERMISSIONS
from marketplace.identity.domain.values import TelegramUserId, UserId
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.submission import ListingSubmissionService
from marketplace.listings.domain.values import ModerationDecisionId, SubmissionId
from marketplace.listings.infrastructure.moderation_repository import (
    PostgresModerationUnitOfWork,
)
from marketplace.listings.infrastructure.submission_repository import (
    PostgresListingSubmissionUnitOfWork,
)
from marketplace.listings.infrastructure.uow import PostgresListingDraftUnitOfWork

pytestmark = pytest.mark.postgres
ENTER = "/api/v1/identity/enter"
REGISTER = "/api/v1/identity/register"
ME = "/api/v1/identity/me"
MODERATORS = "/api/v1/identity/moderators"
CITIES = "/api/v1/discovery/cities"
DRAFTS = "/api/v1/listings/drafts"
QUEUE = "/api/v1/moderation/listings/queue"
CITY = UUID(int=246)
MODERATOR_HEADERS = {"X-Actor-Telegram-User-Id": "43"}
TRACE = "X-Correlation-Id"
REJECTION_BODY = {
    "reason_code": "INCOMPLETE_OR_UNCLEAR",
    "reason_text": "Clarify the rental terms.",
}
PRIVATE_NOTE = "Only for the moderation audit"
LISTINGS = "MODERATE_LISTINGS"
REVIEWS = "MODERATE_REVIEWS"
OWNER = UUID(int=1)
USERNAME = "X-Actor-Telegram-Username"
BODY = {
    "display_name": "Ada",
    "accepted_terms_version": "terms",
    "acknowledged_privacy_notice_version": "privacy",
}


def initial_owner_profile() -> dict[str, object]:
    return BODY | {
        "user_id": str(OWNER),
        "telegram_username": "updated",
        "phone": None,
        "email": None,
        "registration_state": "REGISTERED_CURRENT",
        "direct_contact_disclosure": None,
    }


async def exercise_profile(client: httpx.AsyncClient) -> None:
    expected = initial_owner_profile()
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


async def verify_denials(client: httpx.AsyncClient) -> None:
    revoke = {"permissions": [REVIEWS], "reason": "Reduce scope"}
    for headers, target in (
        (MODERATOR_HEADERS, UUID(int=99)),
        (MODERATOR_HEADERS, OWNER),
        ({}, OWNER),
    ):
        denied = await client.post(
            f"{MODERATORS}/{target}/revocations", headers=headers, json=revoke
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "FORBIDDEN"
    assert (await client.post(ENTER)).json()["user"]["permissions"] == sorted(
        p.name for p in ALL_ADMIN_PERMISSIONS
    )


async def verify_permission_audits(engine: AsyncEngine, target: UUID) -> None:
    async with engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT actor_user_id, target_user_id, action, permissions, reason "
                "FROM marketplace.permission_audit_records ORDER BY id"
            )
        )
        assert rows.all() == [
            (OWNER, target, "GRANT", [LISTINGS, REVIEWS], "Assign queues"),
            (OWNER, target, "REVOKE", [REVIEWS], "Reduce scope"),
            (OWNER, target, "REVOKE", [LISTINGS], "End assignment"),
        ]


async def exercise_moderators(client: httpx.AsyncClient, engine: AsyncEngine) -> None:
    registered = await client.post(REGISTER, headers=MODERATOR_HEADERS, json=BODY)
    assert registered.status_code == 201
    target = UUID(registered.json()["user_id"])
    path = f"{MODERATORS}/{target}"
    grant = {"permissions": [REVIEWS, LISTINGS], "reason": " Assign queues "}
    for changed in (True, False):
        response = await client.post(f"{path}/grants", json=grant)
        assert response.status_code == 200
        assert response.json()["changed"] is changed
        assert response.json()["permissions"] == [LISTINGS, REVIEWS]

    for permission, reason, remaining in (
        (REVIEWS, "Reduce scope", [LISTINGS]),
        (LISTINGS, "End assignment", []),
    ):
        revoke = {"permissions": [permission], "reason": reason}
        result = await client.post(f"{path}/revocations", json=revoke)
        assert result.status_code == 200
        assert result.json()["permissions"] == remaining
        assert result.json()["changed_permissions"] == [permission]
        assert result.json()["role"] == ("MODERATOR" if remaining else "NONE")
        moderator = await client.post(ENTER, headers=MODERATOR_HEADERS)
        assert moderator.status_code == 200
        assert moderator.json()["user"]["permissions"] == remaining
        if remaining:
            await verify_denials(client)
    await verify_permission_audits(engine, target)


def identity_client(
    engine: AsyncEngine, factory: Callable[[], PostgresIdentityUnitOfWork]
) -> httpx.AsyncClient:
    ids = count(1)
    service = IdentityService(
        factory,
        user_id_factory=lambda: UserId(UUID(int=next(ids))),
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    sessions = create_session_factory(engine)
    store = run_path(str(Path(__file__).parents[1] / "identity/fake_rate_limits.py"))[
        "InMemoryRateLimitStore"
    ]
    app = create_app(
        settings=MarketplaceHttpSettings(
            "test", RequiredLegalVersions("terms", "privacy")
        ),
        identity_service=service,
        uow_factory=factory,
        readiness_check=lambda: check_database_connection(engine),
        listing_uow_factory=partial(PostgresListingDraftUnitOfWork, sessions),
        submission_service=ListingSubmissionService(
            partial(PostgresListingSubmissionUnitOfWork, sessions),
            clock=lambda: datetime.now(UTC),
            submission_id_factory=lambda: SubmissionId(uuid4()),
            rate_limiter=PreventiveRateLimitService(store(lambda: datetime.now(UTC))),
        ),
        moderation_service=ListingModerationService(
            partial(PostgresModerationUnitOfWork, sessions),
            clock=lambda: datetime.now(UTC),
            decision_id_factory=lambda: ModerationDecisionId(uuid4()),
        ),
    )
    return httpx.AsyncClient(
        base_url="http://test",
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        headers={"Authorization": "Bearer test", "X-Actor-Telegram-User-Id": "42"},
    )


async def exercise_drafts(client: httpx.AsyncClient) -> None:
    cities = await client.get(CITIES, params={"country_code": "RU", "query": "город"})
    assert cities.status_code == 200
    assert cities.json() == {
        "cities": [
            {
                "city_id": str(CITY),
                "country_code": "RU",
                "name_ru": "Город",
                "region_name": "Регион",
                "label": "Город",
            }
        ]
    }

    price = {"amount": "9999999999999999.99", "currency": "EUR", "period_unit": "WEEK"}
    location = {"city_id": str(CITY), "has_coordinates": True}
    created = await client.post(
        DRAFTS,
        json={
            "title": "Camera kit",
            "price": price,
            "location": {
                "city_id": str(CITY),
                "coordinates": {"latitude": "52.339321", "longitude": "35.351123"},
            },
            "photos": ["photo-1", "photo-2"],
        },
    )
    assert created.status_code == 201
    draft = created.json()
    assert draft["owner_user_id"] == str(OWNER)
    assert draft["price"] == price and draft["location"] == location
    path = f"{DRAFTS}/{draft['listing_id']}"
    fetched = await client.get(path)
    assert fetched.status_code == 200 and fetched.json() == draft
    assert (await client.get(DRAFTS)).json() == {"drafts": [draft]}

    changes = {"title": "Updated camera kit", "price": None, "photos": ["photo-2"]}
    updated = await client.patch(path, json=changes)
    assert updated.status_code == 200
    assert updated.json() == draft | changes | {
        "missing_submission_fields": [
            "description",
            "rental_terms",
            "category",
            "price",
        ],
        "updated_at": updated.json()["updated_at"],
    }
    assert (await client.get(path)).json() == updated.json()
    assert (await client.get(DRAFTS)).json() == {"drafts": [updated.json()]}


async def register_owner(client: httpx.AsyncClient) -> dict[str, object]:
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
        "user_id": str(OWNER),
        "telegram_username": None,
        "is_super_moderator": False,
        "permissions": [],
    }
    duplicate = await client.post(REGISTER, json=BODY)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "DUPLICATE_REGISTRATION"
    return summary


async def exercise(engine: AsyncEngine) -> None:
    factory = partial(PostgresIdentityUnitOfWork, create_session_factory(engine))
    async with identity_client(engine, factory) as client:
        summary = await register_owner(client)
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
        await exercise_moderators(client, engine)
        await exercise_drafts(client)


async def submit_draft(client: httpx.AsyncClient, title: str) -> dict[str, object]:
    price = {"amount": "9999999999999999.99", "currency": "EUR", "period_unit": "DAY"}
    latitude, longitude = "52.339321", "35.351123"
    created = await client.post(
        DRAFTS,
        json={
            "title": title,
            "description": "Complete camera kit",
            "rental_terms": "Pickup at noon",
            "category": "PHOTO_VIDEO",
            "price": price,
            "location": {
                "city_id": str(CITY),
                "coordinates": {"latitude": latitude, "longitude": longitude},
            },
            "photos": ["photo-1"],
        },
    )
    assert created.status_code == 201, created.text
    listing_id = created.json()["listing_id"]
    result = await client.post(f"/api/v1/listings/{listing_id}/submissions")
    assert result.status_code == 201, result.text
    payload = result.json()
    assert payload["listing"]["status"] == "PENDING_MODERATION"
    assert payload["listing"]["is_public_eligible"] is False
    submission = payload["submission"]
    assert submission["is_public"] is False
    assert submission["content"]["price"] == price
    assert submission["content"]["location"] == {
        "city_id": str(CITY),
        "has_coordinates": True,
    }
    assert latitude not in result.text and longitude not in result.text
    return submission


async def register_listing_moderator(
    client: httpx.AsyncClient, factory: Callable[[], PostgresIdentityUnitOfWork]
) -> None:
    admin_headers = {"X-Actor-Telegram-User-Id": "44"}
    registered = await client.post(REGISTER, headers=MODERATOR_HEADERS, json=BODY)
    assert registered.status_code == 201
    moderator_id = registered.json()["user_id"]
    assert (
        await client.post(REGISTER, headers=admin_headers, json=BODY)
    ).status_code == 201
    await SuperModeratorBootstrapService(
        factory, owner_telegram_user_id=TelegramUserId(44)
    ).bootstrap()
    granted = await client.post(
        f"{MODERATORS}/{moderator_id}/grants",
        headers=admin_headers,
        json={"permissions": [LISTINGS], "reason": "Assign listing queue"},
    )
    assert granted.status_code == 200


async def exercise_submission_queue(engine: AsyncEngine) -> None:
    factory = partial(PostgresIdentityUnitOfWork, create_session_factory(engine))
    async with identity_client(engine, factory) as client:
        await register_owner(client)
        await register_listing_moderator(client, factory)
        first = await submit_draft(client, "Camera kit")
        second = await submit_draft(client, "Second camera kit")
        queue = await client.get(QUEUE, headers=MODERATOR_HEADERS)
        assert queue.status_code == 200, queue.text
        assert queue.json() == {
            "entries": [
                {"submission": first, "listing_is_restricted": False},
                {"submission": second, "listing_is_restricted": False},
            ],
        }
        denied = await client.get(QUEUE)
        assert denied.status_code == 403
        assert set(denied.json()) == {"error"}
        assert denied.json()["error"]["code"] == "FORBIDDEN"


async def run_database(
    settings: DatabaseSettings, scenario: Callable[[AsyncEngine], Awaitable[None]]
) -> None:
    engine = create_database_engine(settings)
    try:
        await scenario(engine)
    finally:
        await engine.dispose()


@pytest.fixture
def clean_http_database(
    database_settings: DatabaseSettings,
) -> Iterator[DatabaseSettings]:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    migrator = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    cleanup = text(
        "TRUNCATE marketplace.outbox_events, marketplace.listing_admin_audit_records, "
        "marketplace.listing_moderation_decisions, marketplace.listing_submissions, "
        "marketplace.listing_photos, marketplace.listings, "
        "marketplace.city_catalog, "
        "marketplace.permission_audit_records, "
        "marketplace.administrative_access_permissions, marketplace.administrative_access, "
        "marketplace.direct_contact_disclosure_events, "
        "marketplace.user_legal_record_events, marketplace.users"
    )
    try:
        with migrator.begin() as connection:
            connection.execute(cleanup)
            connection.execute(
                text(
                    "INSERT INTO marketplace.city_catalog "
                    "(city_id, country_code, name_ru, region_name, created_at, updated_at) "
                    "VALUES (:city, 'RU', 'Город', 'Регион', now(), now())"
                ),
                {"city": CITY},
            )
        try:
            yield database_settings
        finally:
            with migrator.begin() as connection:
                connection.execute(cleanup)
    finally:
        migrator.dispose()


@pytest.mark.parametrize(
    "scenario", [exercise, exercise_submission_queue], ids=["identity", "moderation"]
)
def test_postgres_http(
    clean_http_database: DatabaseSettings,
    scenario: Callable[[AsyncEngine], Awaitable[None]],
) -> None:
    run(run_database(clean_http_database, scenario))


def decision_path(submission: dict[str, object], command: str) -> str:
    return f"/api/v1/moderation/listings/submissions/{submission['submission_id']}/{command}"


async def read_decision_and_events(
    engine: AsyncEngine, listing_id: object
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    async with engine.connect() as connection:
        params = {"listing": UUID(str(listing_id))}
        decisions = await connection.execute(
            text(
                "SELECT decision_id, submission_id, outcome, internal_note "
                "FROM marketplace.listing_moderation_decisions WHERE listing_id = :listing"
            ),
            params,
        )
        events = await connection.execute(
            text(
                "SELECT event_type, correlation_id, payload FROM marketplace.outbox_events "
                "WHERE aggregate_id = :listing"
            ),
            params,
        )
        return [dict(row) for row in decisions.mappings()], [
            dict(row) for row in events.mappings()
        ]


async def verify_durable_decision(
    engine: AsyncEngine,
    result: httpx.Response,
    command: str,
    trace: str,
    *,
    note: str | None = None,
) -> None:
    assert result.status_code == 200, result.text
    assert result.headers[TRACE] == trace
    body = result.json()
    decision_id = body["decision"]["decision_id"]
    submission_id = body["submission"]["submission_id"]
    listing_id = body["listing"]["listing_id"]
    decisions, events = await read_decision_and_events(engine, listing_id)
    outcome = "APPROVED" if command == "approve" else "REJECTED"
    assert decisions == [
        {
            "decision_id": UUID(decision_id),
            "submission_id": UUID(submission_id),
            "outcome": outcome,
            "internal_note": note,
        }
    ]
    (event,) = events
    assert event["event_type"] == f"listing.moderation.{outcome.lower()}.v1"
    assert event["correlation_id"] == trace
    payload = event["payload"]
    assert isinstance(payload, dict)
    assert payload["correlation_id"] == trace
    assert payload["decision_id"] == decision_id
    assert payload["submission_id"] == submission_id
    assert payload["listing_id"] == listing_id
    for private in (
        PRIVATE_NOTE,
        "internal_note",
        "52.339321",
        "35.351123",
        "latitude",
        "longitude",
    ):
        assert private not in result.text
        assert private not in repr(payload)


async def exercise_runtime_correlation(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    rejected = await submit_draft(client, "Reject with hyphen")
    response = await client.post(
        decision_path(rejected, "reject"),
        headers=MODERATOR_HEADERS | {TRACE: "-"},
        json=REJECTION_BODY | {"internal_note": PRIVATE_NOTE},
    )
    await verify_durable_decision(engine, response, "reject", "-", note=PRIVATE_NOTE)
    seen = set()
    for headers in ({}, {TRACE: "bad header with spaces"}):
        approved = await submit_draft(client, "Approve with generated trace")
        response = await client.post(
            decision_path(approved, "approve"), headers=MODERATOR_HEADERS | headers
        )
        trace = response.headers[TRACE]
        assert UUID(trace).version == 4 and trace not in seen
        seen.add(trace)
        await verify_durable_decision(engine, response, "approve", trace)


async def exercise_concurrent_runtime_decisions(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    first = await submit_draft(client, "Approve concurrently")
    second = await submit_draft(client, "Reject concurrently")
    approved, rejected = await gather(
        client.post(
            decision_path(first, "approve"), headers=MODERATOR_HEADERS | {TRACE: "-"}
        ),
        client.post(
            decision_path(second, "reject"),
            headers=MODERATOR_HEADERS | {TRACE: "req.concurrent-2"},
            json=REJECTION_BODY,
        ),
    )
    assert approved.json()["listing"]["listing_id"] == first["listing_id"]
    assert rejected.json()["listing"]["listing_id"] == second["listing_id"]
    await verify_durable_decision(engine, approved, "approve", "-")
    await verify_durable_decision(engine, rejected, "reject", "req.concurrent-2")


async def exercise_runtime_withdrawal(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> None:
    original = await submit_draft(client, "Withdraw and resubmit")
    listing_id = original["listing_id"]
    listing_path = f"/api/v1/listings/{listing_id}/submissions"
    withdrawn = await client.post(f"{listing_path}/withdraw")
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["listing"]["status"] == "DRAFT"
    assert withdrawn.json()["listing"]["active_submission_id"] is None
    assert withdrawn.json()["submission"]["submission_id"] == original["submission_id"]
    assert withdrawn.json()["submission"]["status"] == "WITHDRAWN"
    assert await read_decision_and_events(engine, listing_id) == ([], [])
    resubmitted = await client.post(listing_path)
    assert resubmitted.status_code == 201, resubmitted.text
    current = resubmitted.json()["submission"]
    assert current["submission_id"] != original["submission_id"]
    approved = await client.post(
        decision_path(current, "approve"),
        headers=MODERATOR_HEADERS | {TRACE: "resubmitted"},
    )
    await verify_durable_decision(engine, approved, "approve", "resubmitted")
    before = await read_decision_and_events(engine, listing_id)
    stale = await client.post(
        decision_path(original, "reject"),
        headers=MODERATOR_HEADERS,
        json=REJECTION_BODY,
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "CONFLICT"
    assert await read_decision_and_events(engine, listing_id) == before


def test_runtime_moderation_commands_postgres(
    clean_http_database: DatabaseSettings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    redis = AsyncMock()
    redis.register_script = lambda _script: AsyncMock(return_value=(1, 3600000))
    monkeypatch.setattr(
        "marketplace.http.app.create_redis_client", lambda _settings: redis
    )
    logger = logging.getLogger("marketplace")
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logging.getLogger("uvicorn.access"), "disabled", False)
    env = {
        "MARKETPLACE_GATEWAY_SERVICE_TOKEN": "test",
        "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN": "test-notification",
        "MARKETPLACE_REQUIRED_TERMS_VERSION": "terms",
        "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION": "privacy",
        "MARKETPLACE_DATABASE_URL": clean_http_database.database_url,
        "MARKETPLACE_REDIS_URL": "redis://marketplace_rl:stub@localhost/0",
    }

    async def exercise_runtime(engine: AsyncEngine) -> None:
        app = create_runtime_app(env)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                base_url="http://test",
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                headers={
                    "Authorization": "Bearer test",
                    "X-Actor-Telegram-User-Id": "42",
                },
            ) as client,
        ):
            assert (await client.post(REGISTER, json=BODY)).status_code == 201
            await register_listing_moderator(
                client,
                partial(PostgresIdentityUnitOfWork, create_session_factory(engine)),
            )
            await exercise_runtime_correlation(client, engine)
            await exercise_concurrent_runtime_decisions(client, engine)
            await exercise_runtime_withdrawal(client, engine)

    with caplog.at_level(logging.INFO, logger="marketplace"):
        run(run_database(clean_http_database, exercise_runtime))
    assert "status_code=200" in caplog.text
    assert PRIVATE_NOTE not in caplog.text
