"""Live PostgreSQL HTTP integration tests for POST /api/v1/internal/notifications/revalidate."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from marketplace.db.engine import create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.discovery.domain.location import CityId, GeoPoint
from marketplace.http import app as http_app
from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.application.grants import ModeratorGrantService
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.permissions import AdminPermission
from marketplace.identity.domain.rate_limits import RateLimitDecision
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.identity.infrastructure.uow import PostgresIdentityUnitOfWork
from marketplace.listings.application.drafts import (
    ListingDraftService,
    LocationDraftInput,
)
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.submission import ListingSubmissionService
from marketplace.listings.domain.moderation import (
    ListingRejectionReasonCode,
    ModerationDecisionId,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import SubmissionId
from marketplace.listings.domain.values import ListingCategory, ListingId
from marketplace.listings.infrastructure.moderation_repository import (
    PostgresModerationUnitOfWork,
)
from marketplace.listings.infrastructure.submission_repository import (
    PostgresListingSubmissionUnitOfWork,
)
from marketplace.listings.infrastructure.uow import PostgresListingDraftUnitOfWork
from marketplace.outbox.domain import OutboxEventId

pytestmark = pytest.mark.postgres

ROUTE = "/api/v1/internal/notifications/revalidate"
GW_TOKEN = "pg-http-gateway-token"
NTF_TOKEN = "pg-http-notification-token"
START = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)
DECIDED = START + timedelta(hours=1)
VERSIONS = RequiredLegalVersions("terms-v2", "privacy-v3")
OWNER, MODERATOR, SUPER_MODERATOR = (UserId(UUID(int=i)) for i in range(1, 4))
CITY = CityId(UUID(int=21))
POINT = GeoPoint(Decimal("55.755800"), Decimal("37.617300"))
CLEANUP = text(
    "TRUNCATE marketplace.outbox_events, marketplace.listing_admin_audit_records, "
    "marketplace.listing_moderation_decisions, marketplace.listing_submissions, "
    "marketplace.listing_photos, marketplace.listings, marketplace.city_catalog, "
    "marketplace.permission_audit_records, marketplace.administrative_access_permissions, "
    "marketplace.administrative_access, marketplace.direct_contact_disclosure_events, "
    "marketplace.user_legal_record_events, marketplace.users"
)


def _actor(uid: UserId) -> TrustedTelegramIdentity:
    return TrustedTelegramIdentity(TelegramUserId(800000 + uid.value.int))


class _AllowRateLimit:
    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        return RateLimitDecision(True, max_requests, max_requests - 1, 0)


class _PgHttpHarness:
    def __init__(
        self,
        database_url: str,
        engine: AsyncEngine,
        migrator: Engine,
        runner: asyncio.Runner,
    ) -> None:
        self.database_url = database_url
        self.engine = engine
        self.migrator = migrator
        self.run = runner.run
        self.sessions = create_session_factory(engine)
        self._events = count(5000)
        self._decisions = count(6000)
        self._submissions = count(7000)

    def _identity_uow(self) -> PostgresIdentityUnitOfWork:
        return PostgresIdentityUnitOfWork(self.sessions, clock=lambda: START)

    def _moderation_uow(self) -> PostgresModerationUnitOfWork:
        return PostgresModerationUnitOfWork(
            self.sessions,
            clock=lambda: DECIDED,
            correlation_id="ntf-http-pg-test",
            event_id_factory=lambda: OutboxEventId(UUID(int=next(self._events))),
        )

    def exec_admin_sql(self, sql: str, **params: object) -> None:
        with self.migrator.begin() as conn:
            conn.execute(text(sql), params)

    def exec_admin_tx(self, statements: list[tuple[str, dict[str, object]]]) -> None:
        with self.migrator.begin() as conn:
            for sql, params in statements:
                conn.execute(text(sql), params)

    async def init_users_and_city(self) -> None:
        self.exec_admin_sql(
            "INSERT INTO marketplace.city_catalog "
            "(city_id, country_code, name_ru, region_name, created_at, updated_at) "
            "VALUES (:id, 'RU', 'Москва', 'Москва', :at, :at)",
            id=CITY.value,
            at=START,
        )
        for uid in (OWNER, MODERATOR, SUPER_MODERATOR):
            svc = IdentityService(
                self._identity_uow,
                user_id_factory=lambda uid=uid: uid,
                clock=lambda: START,
            )
            await svc.register(
                actor=_actor(uid),
                display_name="Owner",
                accepted_terms_version=VERSIONS.terms_version,
                acknowledged_privacy_notice_version=VERSIONS.privacy_notice_version,
                required_versions=VERSIONS,
            )
        await SuperModeratorBootstrapService(
            self._identity_uow,
            owner_telegram_user_id=_actor(SUPER_MODERATOR).telegram_user_id,
        ).bootstrap()
        await ModeratorGrantService(
            self._identity_uow, clock=lambda: START
        ).grant_permissions(
            actor=_actor(SUPER_MODERATOR),
            target_user_id=MODERATOR,
            permissions=frozenset({AdminPermission.MODERATE_LISTINGS}),
            reason="Moderation",
            required_versions=VERSIONS,
        )

    async def create_submit_and_decide(
        self, listing_id: ListingId, *, title: str, reject: bool
    ) -> UUID:
        drafts = ListingDraftService(
            lambda: PostgresListingDraftUnitOfWork(self.sessions),
            clock=lambda: START,
            listing_id_factory=lambda: listing_id,
        )
        await drafts.create_draft(
            actor=_actor(OWNER),
            required_versions=VERSIONS,
            title=title,
            description="Complete rental item",
            rental_terms="Daily pickup",
            category=ListingCategory.TOOLS,
            price=RentalPrice(Decimal("20.00"), Currency.EUR, RentalPeriodUnit.DAY),
            location=LocationDraftInput(CITY, POINT),
            photos=["photo1"],
        )
        sub = await ListingSubmissionService(
            lambda: PostgresListingSubmissionUnitOfWork(self.sessions),
            clock=lambda: START,
            submission_id_factory=lambda: SubmissionId(
                UUID(int=next(self._submissions))
            ),
            rate_limiter=PreventiveRateLimitService(_AllowRateLimit()),
        ).submit_listing(
            actor=_actor(OWNER), listing_id=listing_id, required_versions=VERSIONS
        )
        mod = ListingModerationService(
            self._moderation_uow,
            clock=lambda: DECIDED,
            decision_id_factory=lambda: ModerationDecisionId(
                UUID(int=next(self._decisions))
            ),
        )
        if reject:
            res = await mod.reject_submission(
                actor=_actor(MODERATOR),
                submission_id=sub.submission.submission_id,
                reason_code=ListingRejectionReasonCode.INCOMPLETE_OR_UNCLEAR,
                reason_text="Добавьте фото комплектации",
                internal_note="TOP SECRET NOTE",
                required_versions=VERSIONS,
            )
        else:
            res = await mod.approve_submission(
                actor=_actor(MODERATOR),
                submission_id=sub.submission.submission_id,
                internal_note="TOP SECRET NOTE",
                required_versions=VERSIONS,
            )
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT event_id FROM marketplace.outbox_events "
                        "WHERE payload ->> 'decision_id' = :did"
                    ),
                    {"did": str(res.decision.decision_id.value)},
                )
            ).one()
        return UUID(str(row[0]))


@pytest.fixture
def pg_http(
    database_settings: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_PgHttpHarness]:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    migrator = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    with migrator.begin() as conn:
        conn.execute(CLEANUP)
    engine = create_async_engine(database_settings.database_url, hide_parameters=True)
    redis = AsyncMock()
    monkeypatch.setattr(http_app, "create_redis_client", lambda _s: redis)
    with asyncio.Runner() as runner:
        harness = _PgHttpHarness(
            database_settings.database_url, engine, migrator, runner
        )
        runner.run(harness.init_users_and_city())
        try:
            yield harness
        finally:
            runner.run(engine.dispose())
            with migrator.begin() as conn:
                conn.execute(CLEANUP)
            migrator.dispose()


def _runtime_env(database_url: str) -> dict[str, str]:
    return {
        "MARKETPLACE_GATEWAY_SERVICE_TOKEN": GW_TOKEN,
        "MARKETPLACE_NOTIFICATION_SERVICE_TOKEN": NTF_TOKEN,
        "MARKETPLACE_REQUIRED_TERMS_VERSION": VERSIONS.terms_version,
        "MARKETPLACE_REQUIRED_PRIVACY_NOTICE_VERSION": VERSIONS.privacy_notice_version,
        "MARKETPLACE_DATABASE_URL": database_url,
        "MARKETPLACE_REDIS_URL": "redis://marketplace_rl:dummy@localhost/0",
    }


def test_runtime_http_revalidation_end_to_end_auth_policy_and_failures(
    pg_http: _PgHttpHarness,
) -> None:
    lid_app, lid_rej = ListingId(uuid4()), ListingId(uuid4())
    ntf_headers = {
        "Authorization": f"Bearer {NTF_TOKEN}",
        "X-Correlation-Id": "pg-e2e-trace",
    }
    gw_headers = {
        "Authorization": f"Bearer {GW_TOKEN}",
        "X-Actor-Telegram-User-Id": str(_actor(OWNER).telegram_user_id.value),
    }

    async def scenario() -> None:
        ev_app = await pg_http.create_submit_and_decide(
            lid_app, title="Makita Saw", reject=False
        )
        ev_rej = await pg_http.create_submit_and_decide(
            lid_rej, title="Submitted Saw", reject=True
        )
        req_app = {
            "event_id": str(ev_app),
            "notification_category": "listing.moderation.approved.v1",
            "recipient_user_id": str(OWNER.value),
            "target_entity_id": str(lid_app.value),
            "content_version": 1,
        }
        req_rej = {
            "event_id": str(ev_rej),
            "notification_category": "listing.moderation.rejected.v1",
            "recipient_user_id": str(OWNER.value),
            "target_entity_id": str(lid_rej.value),
            "content_version": 1,
        }

        app = http_app.create_runtime_app(_runtime_env(pg_http.database_url))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test",
            ) as client,
        ):
            # Scoped auth checks against real runtime app.
            assert (await client.post(ROUTE, json=req_app)).status_code == 401
            assert (
                await client.post(ROUTE, json=req_app, headers=gw_headers)
            ).status_code == 403
            assert (
                await client.post("/api/v1/identity/enter", headers=ntf_headers)
            ).status_code == 403
            assert (
                await client.post(
                    ROUTE,
                    json=req_app,
                    headers=ntf_headers | {"X-Actor-Telegram-User-Id": "42"},
                )
            ).status_code == 403

            assert (
                await client.post(
                    ROUTE,
                    json=req_app,
                    headers=ntf_headers | {"X-Actor-Telegram-Language-Code": "ru"},
                )
            ).status_code == 403

            # Approved PENDING event -> 200 deliverable with live eligibility and zero secrets.
            r_app = await client.post(ROUTE, json=req_app, headers=ntf_headers)
            assert r_app.status_code == 200
            assert r_app.headers["X-Correlation-Id"] == "pg-e2e-trace"
            assert "TOP SECRET NOTE" not in r_app.text
            assert r_app.json() == {
                **req_app,
                "deliverable": True,
                "reason_code": None,
                "telegram_user_id": _actor(OWNER).telegram_user_id.value,
                "context": {
                    "listing_title": "Makita Saw",
                    "is_public_eligible": True,
                },
            }

            # Rejected event preserved after subsequent listing edit with original title.
            pg_http.exec_admin_sql(
                "UPDATE marketplace.listings SET title = 'Edited Later', "
                "normalized_title = 'edited later', "
                "status = 'DRAFT', content_version = 2 WHERE listing_id = :lid",
                lid=lid_rej.value,
            )
            r_rej = await client.post(ROUTE, json=req_rej, headers=ntf_headers)
            assert r_rej.status_code == 200
            assert r_rej.json()["context"] == {
                "listing_title": "Submitted Saw",
                "rejection_reason_code": "INCOMPLETE_OR_UNCLEAR",
                "rejection_reason_text": "Добавьте фото комплектации",
            }

            # Scoped Option B: older legal version delivers; missing legal record suppresses.
            pg_http.exec_admin_sql(
                "UPDATE marketplace.users SET current_terms_version = 'terms-v1' "
                "WHERE user_id = :uid",
                uid=OWNER.value,
            )
            assert (await client.post(ROUTE, json=req_app, headers=ntf_headers)).json()[
                "deliverable"
            ] is True

            pg_http.exec_admin_sql(
                "UPDATE marketplace.users SET current_terms_version = NULL, "
                "current_terms_accepted_at = NULL WHERE user_id = :uid",
                uid=OWNER.value,
            )
            r_legal = await client.post(ROUTE, json=req_app, headers=ntf_headers)
            assert r_legal.status_code == 200
            assert r_legal.json()["deliverable"] is False
            assert r_legal.json()["reason_code"] == "LEGAL_RECORDS_REQUIRED"
            assert r_legal.json()["telegram_user_id"] is None
            assert r_legal.json()["context"] is None

            # Hard deletion suppresses with LISTING_DELETED.
            pg_http.exec_admin_tx(
                [
                    (
                        "UPDATE marketplace.users SET current_terms_version = 'terms-v2', "
                        "current_terms_accepted_at = :ts WHERE user_id = :uid",
                        {"ts": START, "uid": OWNER.value},
                    ),
                    (
                        "DELETE FROM marketplace.listing_photos WHERE listing_id = :lid",
                        {"lid": lid_app.value},
                    ),
                    (
                        "DELETE FROM marketplace.listings WHERE listing_id = :lid",
                        {"lid": lid_app.value},
                    ),
                ]
            )
            r_del = await client.post(ROUTE, json=req_app, headers=ntf_headers)
            assert r_del.status_code == 200
            assert r_del.json()["deliverable"] is False
            assert r_del.json()["reason_code"] == "LISTING_DELETED"

            # Corrupted PostgreSQL timestamp ('infinity') -> HTTP 500 UNAVAILABLE (sanitized).
            pg_http.exec_admin_sql(
                "UPDATE marketplace.users SET current_terms_accepted_at = 'infinity'::timestamptz "
                "WHERE user_id = :uid",
                uid=OWNER.value,
            )
            r_corrupt = await client.post(ROUTE, json=req_rej, headers=ntf_headers)
            assert r_corrupt.status_code == 500
            assert r_corrupt.json() == {
                "error": {
                    "code": "UNAVAILABLE",
                    "message": "Internal service error",
                    "correlation_id": "pg-e2e-trace",
                }
            }

        # Unreachable PostgreSQL -> HTTP 503 UNAVAILABLE (retryable, sanitized).
        bad_app = http_app.create_runtime_app(
            _runtime_env(
                "postgresql+psycopg://marketplace_app:bad@127.0.0.1:1/marketplace_test"
            )
        )
        async with (
            bad_app.router.lifespan_context(bad_app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=bad_app, raise_app_exceptions=False),
                base_url="http://test",
            ) as bad_client,
        ):
            r_503 = await bad_client.post(ROUTE, json=req_rej, headers=ntf_headers)
            assert r_503.status_code == 503
            assert r_503.json() == {
                "error": {
                    "code": "UNAVAILABLE",
                    "message": "Unavailable",
                    "correlation_id": "pg-e2e-trace",
                }
            }

    pg_http.run(scenario())
