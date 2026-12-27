"""Live PostgreSQL integration tests for Marketplace notification revalidation."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from marketplace.db.engine import create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.discovery.domain.location import CityId, GeoPoint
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
from marketplace.listings.application.lifecycle import ListingLifecycleService
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.revalidation import (
    ModerationNotificationRevalidationService,
)
from marketplace.listings.application.revalidation_ports import (
    CorruptedRevalidationStateError,
    ModerationRevalidationContext,
    NotificationCategory,
    RevalidationRequest,
    RevalidationStorageUnavailableError,
)
from marketplace.listings.application.submission import ListingSubmissionService
from marketplace.listings.domain.eligibility import ListingAdminActionId
from marketplace.listings.domain.moderation import (
    ListingRejectionReasonCode,
    ModerationDecisionId,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import SubmissionId
from marketplace.listings.domain.values import ListingCategory, ListingId
from marketplace.listings.infrastructure.lifecycle_repository import (
    PostgresListingLifecycleUnitOfWork,
)
from marketplace.listings.infrastructure.moderation_repository import (
    PostgresModerationUnitOfWork,
)
from marketplace.listings.infrastructure.revalidation_uow import (
    PostgresNotificationRevalidationUnitOfWork,
)
from marketplace.listings.infrastructure.submission_repository import (
    PostgresListingSubmissionUnitOfWork,
)
from marketplace.listings.infrastructure.uow import PostgresListingDraftUnitOfWork
from marketplace.outbox.domain import OutboxEventId

pytestmark = pytest.mark.postgres

START = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)
DECIDED = START + timedelta(hours=1)
VERSIONS = RequiredLegalVersions("terms-v2", "privacy-v3")
OWNER, MODERATOR, SUPER_MODERATOR = (UserId(UUID(int=i)) for i in range(1, 4))
CITY = CityId(UUID(int=20))
POINT = GeoPoint(Decimal("55.755800"), Decimal("37.617300"))
CLEANUP = text(
    "TRUNCATE marketplace.outbox_events, marketplace.listing_admin_audit_records, "
    "marketplace.listing_moderation_decisions, marketplace.listing_submissions, "
    "marketplace.listing_photos, marketplace.listings, marketplace.city_catalog, "
    "marketplace.permission_audit_records, marketplace.administrative_access_permissions, "
    "marketplace.administrative_access, marketplace.direct_contact_disclosure_events, "
    "marketplace.user_legal_record_events, marketplace.users"
)


def _actor(user_id: UserId) -> TrustedTelegramIdentity:
    return TrustedTelegramIdentity(TelegramUserId(700000 + user_id.value.int))


class _AllowRateLimit:
    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        return RateLimitDecision(True, max_requests, max_requests - 1, 0)


class _Harness:
    def __init__(
        self, engine: AsyncEngine, migrator: Engine, runner: asyncio.Runner
    ) -> None:
        self.engine = engine
        self.migrator = migrator
        self.run = runner.run
        self.sessions = create_session_factory(engine)
        self._events = count(1000)
        self._decisions = count(2000)
        self._submissions = count(3000)
        self._audits = count(4000)
        self.revalidation = ModerationNotificationRevalidationService(self.uow)

    def uow(self) -> PostgresNotificationRevalidationUnitOfWork:
        return PostgresNotificationRevalidationUnitOfWork(self.sessions)

    def _identity_uow(self) -> PostgresIdentityUnitOfWork:
        return PostgresIdentityUnitOfWork(self.sessions, clock=lambda: START)

    def _moderation_uow(self) -> PostgresModerationUnitOfWork:
        return PostgresModerationUnitOfWork(
            self.sessions,
            clock=lambda: DECIDED,
            correlation_id="revalidation.pg.test",
            event_id_factory=lambda: OutboxEventId(UUID(int=next(self._events))),
        )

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
                display_name="User",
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

    async def create_and_submit(
        self, listing_id: ListingId, *, title: str = "Original Drill"
    ) -> SubmissionId:
        drafts = ListingDraftService(
            lambda: PostgresListingDraftUnitOfWork(self.sessions),
            clock=lambda: START,
            listing_id_factory=lambda: listing_id,
        )
        await drafts.create_draft(
            actor=_actor(OWNER),
            required_versions=VERSIONS,
            title=title,
            description="Complete professional drill set",
            rental_terms="Daily pickup",
            category=ListingCategory.TOOLS,
            price=RentalPrice(Decimal("15.00"), Currency.EUR, RentalPeriodUnit.DAY),
            location=LocationDraftInput(CITY, POINT),
            photos=["photo1"],
        )
        return await self.submit_existing(listing_id)

    async def submit_existing(
        self, listing_id: ListingId, *, at: datetime = START
    ) -> SubmissionId:
        svc = ListingSubmissionService(
            lambda: PostgresListingSubmissionUnitOfWork(self.sessions),
            clock=lambda: at,
            submission_id_factory=lambda: SubmissionId(
                UUID(int=next(self._submissions))
            ),
            rate_limiter=PreventiveRateLimitService(_AllowRateLimit()),
        )
        res = await svc.submit_listing(
            actor=_actor(OWNER), listing_id=listing_id, required_versions=VERSIONS
        )
        return res.submission.submission_id

    async def decide(
        self,
        submission_id: SubmissionId,
        *,
        reject: bool = False,
        at: datetime = DECIDED,
    ) -> UUID:
        svc = ListingModerationService(
            self._moderation_uow,
            clock=lambda: at,
            decision_id_factory=lambda: ModerationDecisionId(
                UUID(int=next(self._decisions))
            ),
        )
        if reject:
            res = await svc.reject_submission(
                actor=_actor(MODERATOR),
                submission_id=submission_id,
                reason_code=ListingRejectionReasonCode.INCOMPLETE_OR_UNCLEAR,
                reason_text="Уточните комплектацию",
                internal_note="SECRET INTERNAL NOTE",
                required_versions=VERSIONS,
            )
        else:
            res = await svc.approve_submission(
                actor=_actor(MODERATOR),
                submission_id=submission_id,
                internal_note="SECRET INTERNAL NOTE",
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

    async def lifecycle(self) -> ListingLifecycleService:
        return ListingLifecycleService(
            lambda: PostgresListingLifecycleUnitOfWork(
                self.sessions,
                clock=lambda: DECIDED + timedelta(minutes=5),
                correlation_id="lifecycle.pg.test",
                event_id_factory=lambda: OutboxEventId(UUID(int=next(self._events))),
            ),
            clock=lambda: DECIDED + timedelta(minutes=5),
            audit_id_factory=lambda: ListingAdminActionId(UUID(int=next(self._audits))),
        )

    def exec_admin_sql(self, sql: str, **params: object) -> None:
        with self.migrator.begin() as conn:
            conn.execute(text(sql), params)

    def exec_admin_tx(self, statements: list[tuple[str, dict[str, object]]]) -> None:
        with self.migrator.begin() as conn:
            for sql, params in statements:
                conn.execute(text(sql), params)


@pytest.fixture
def pg(database_settings: DatabaseSettings) -> Iterator[_Harness]:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    migrator = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    with migrator.begin() as conn:
        conn.execute(CLEANUP)
    engine = create_async_engine(
        database_settings.database_url,
        hide_parameters=True,
        connect_args={"options": "-c timezone=Europe/Bucharest"},
    )
    with asyncio.Runner() as runner:
        harness = _Harness(engine, migrator, runner)
        runner.run(harness.init_users_and_city())
        try:
            yield harness
        finally:
            runner.run(engine.dispose())
            with migrator.begin() as conn:
                conn.execute(CLEANUP)
            migrator.dispose()


def test_pending_outbox_approved_live_eligibility_and_superseded_on_edit(
    pg: _Harness,
) -> None:
    lid = ListingId(uuid4())

    async def scenario() -> None:
        sub_id = await pg.create_and_submit(lid, title="Bosch Hammer Drill")
        event_id = await pg.decide(sub_id, reject=False)
        req = RevalidationRequest(
            event_id,
            NotificationCategory.LISTING_MODERATION_APPROVED,
            OWNER.value,
            lid.value,
            1,
        )

        # Committed PENDING outbox row succeeds before relay marks PUBLISHED.
        res = await pg.revalidation.revalidate(req)
        assert res.deliverable is True
        assert res.telegram_user_id == _actor(OWNER).telegram_user_id.value
        assert res.context == ModerationRevalidationContext(
            listing_title="Bosch Hammer Drill", is_public_eligible=True
        )
        assert "SECRET INTERNAL NOTE" not in repr(res)

        # Inactive listing -> still deliverable approval, live is_public_eligible=False.
        pg.exec_admin_sql(
            "UPDATE marketplace.listings SET is_active = false WHERE listing_id = :id",
            id=lid.value,
        )
        res_inactive = await pg.revalidation.revalidate(req)
        assert res_inactive.deliverable is True
        assert res_inactive.context is not None
        assert res_inactive.context.is_public_eligible is False

        # Restricted active listing -> live is_public_eligible=False.
        pg.exec_admin_sql(
            "UPDATE marketplace.listings "
            "SET is_active = true, is_restricted = true WHERE listing_id = :id",
            id=lid.value,
        )
        res_restricted = await pg.revalidation.revalidate(req)
        assert res_restricted.deliverable is True
        assert res_restricted.context is not None
        assert res_restricted.context.is_public_eligible is False

        # Editing listing invalidates approval -> SUPERSEDED_BY_LISTING_CHANGE.
        pg.exec_admin_sql(
            "UPDATE marketplace.listings SET status = 'DRAFT', content_version = 2, "
            "approved_content_version = NULL, is_active = false WHERE listing_id = :id",
            id=lid.value,
        )
        res_superseded = await pg.revalidation.revalidate(req)
        assert res_superseded.deliverable is False
        assert res_superseded.reason_code == "SUPERSEDED_BY_LISTING_CHANGE"
        assert res_superseded.telegram_user_id is None

    pg.run(scenario())


def test_rejected_preserved_across_edit_same_version_resubmission_and_equal_timestamps(
    pg: _Harness,
) -> None:
    lid1, lid2 = ListingId(uuid4()), ListingId(uuid4())

    async def scenario() -> None:
        # Scenario 1: Reject v1 -> edit title (v2) -> resubmit -> approve v2.
        sub1 = await pg.create_and_submit(lid1, title="Original Submitted Title")
        rej_event_1 = await pg.decide(sub1, reject=True)
        pg.exec_admin_sql(
            "UPDATE marketplace.listings SET title = 'Brand New Approved Title', "
            "normalized_title = 'brand new approved title', "
            "status = 'DRAFT', content_version = 2 WHERE listing_id = :id",
            id=lid1.value,
        )
        sub2 = await pg.submit_existing(lid1, at=DECIDED + timedelta(minutes=1))
        await pg.decide(sub2, reject=False, at=DECIDED + timedelta(minutes=2))

        res_rej_1 = await pg.revalidation.revalidate(
            RevalidationRequest(
                rej_event_1,
                NotificationCategory.LISTING_MODERATION_REJECTED,
                OWNER.value,
                lid1.value,
                1,
            )
        )
        assert res_rej_1.deliverable is True
        assert res_rej_1.context == ModerationRevalidationContext(
            listing_title="Original Submitted Title",
            rejection_reason_code="INCOMPLETE_OR_UNCLEAR",
            rejection_reason_text="Уточните комплектацию",
        )

        # Scenario 2: Same-version resubmission + equal decided_at timestamps (F2).
        sub_a = await pg.create_and_submit(lid2, title="Same Version Item")
        rej_event_2 = await pg.decide(sub_a, reject=True, at=DECIDED)
        sub_b = await pg.submit_existing(lid2, at=DECIDED)
        app_event_2 = await pg.decide(sub_b, reject=False, at=DECIDED)

        res_rej_2 = await pg.revalidation.revalidate(
            RevalidationRequest(
                rej_event_2,
                NotificationCategory.LISTING_MODERATION_REJECTED,
                OWNER.value,
                lid2.value,
                1,
            )
        )
        res_app_2 = await pg.revalidation.revalidate(
            RevalidationRequest(
                app_event_2,
                NotificationCategory.LISTING_MODERATION_APPROVED,
                OWNER.value,
                lid2.value,
                1,
            )
        )
        assert res_rej_2.deliverable is True
        assert res_app_2.deliverable is True

    pg.run(scenario())


def test_hard_deletion_scoped_option_b_and_forged_requests(pg: _Harness) -> None:
    lid_app, lid_rej = ListingId(uuid4()), ListingId(uuid4())

    async def scenario() -> None:
        sub_a = await pg.create_and_submit(lid_app, title="Approved Listing")
        ev_a = await pg.decide(sub_a, reject=False)
        sub_r = await pg.create_and_submit(lid_rej, title="Rejected Listing")
        ev_r = await pg.decide(sub_r, reject=True)

        req_a = RevalidationRequest(
            ev_a,
            NotificationCategory.LISTING_MODERATION_APPROVED,
            OWNER.value,
            lid_app.value,
            1,
        )
        req_r = RevalidationRequest(
            ev_r,
            NotificationCategory.LISTING_MODERATION_REJECTED,
            OWNER.value,
            lid_rej.value,
            1,
        )

        # Scoped Option B (OQ-027): older Terms/Privacy versions + independent direct consent pass.
        pg.exec_admin_tx(
            [
                (
                    "UPDATE marketplace.users SET current_terms_version = 'terms-v1', "
                    "current_privacy_version = 'privacy-v1' WHERE user_id = :uid",
                    {"uid": OWNER.value},
                ),
                (
                    "INSERT INTO marketplace.direct_contact_disclosure_events "
                    "(user_id, action, version, recorded_at) "
                    "VALUES (:uid, 'WITHDRAWN', 'disclosure-v1', :ts)",
                    {"uid": OWNER.value, "ts": START},
                ),
            ]
        )
        assert (await pg.revalidation.revalidate(req_a)).deliverable is True
        assert (await pg.revalidation.revalidate(req_r)).deliverable is True

        # Missing / withdrawn required legal records -> LEGAL_RECORDS_REQUIRED.
        pg.exec_admin_sql(
            "UPDATE marketplace.users SET current_terms_version = NULL, "
            "current_terms_accepted_at = NULL WHERE user_id = :uid",
            uid=OWNER.value,
        )
        denied_legal = await pg.revalidation.revalidate(req_a)
        assert denied_legal.deliverable is False
        assert denied_legal.reason_code == "LEGAL_RECORDS_REQUIRED"
        assert denied_legal.telegram_user_id is None

        # Restore legal records for remaining checks.
        pg.exec_admin_sql(
            "UPDATE marketplace.users SET current_terms_version = 'terms-v2', "
            "current_terms_accepted_at = :ts, current_privacy_version = 'privacy-v3' "
            "WHERE user_id = :uid",
            ts=START,
            uid=OWNER.value,
        )

        # Forged requests & non-moderation availability event -> REQUEST_EVENT_MISMATCH.
        assert (
            await pg.revalidation.revalidate(
                RevalidationRequest(
                    uuid4(),
                    NotificationCategory.LISTING_MODERATION_APPROVED,
                    OWNER.value,
                    lid_app.value,
                    1,
                )
            )
        ).reason_code == "EVENT_NOT_FOUND"
        assert (
            await pg.revalidation.revalidate(
                RevalidationRequest(
                    ev_a,
                    NotificationCategory.LISTING_MODERATION_REJECTED,
                    OWNER.value,
                    lid_app.value,
                    1,
                )
            )
        ).reason_code == "REQUEST_EVENT_MISMATCH"

        lifecycle = await pg.lifecycle()
        await lifecycle.unpublish_listing(
            actor=_actor(OWNER), listing_id=lid_app, required_versions=VERSIONS
        )
        async with pg.engine.begin() as conn:
            avail_id = UUID(
                str(
                    (
                        await conn.execute(
                            text(
                                "SELECT event_id FROM marketplace.outbox_events "
                                "WHERE event_type = 'listing.availability.changed.v1' LIMIT 1"
                            )
                        )
                    ).scalar_one()
                )
            )
        assert (
            await pg.revalidation.revalidate(
                RevalidationRequest(
                    avail_id,
                    NotificationCategory.LISTING_MODERATION_APPROVED,
                    OWNER.value,
                    lid_app.value,
                    1,
                )
            )
        ).reason_code == "REQUEST_EVENT_MISMATCH"

        # Hard deletion suppresses BOTH approved and rejected categories with LISTING_DELETED.
        pg.exec_admin_tx(
            [
                (
                    "DELETE FROM marketplace.listing_photos WHERE listing_id IN (:a, :r)",
                    {"a": lid_app.value, "r": lid_rej.value},
                ),
                (
                    "DELETE FROM marketplace.listings WHERE listing_id IN (:a, :r)",
                    {"a": lid_app.value, "r": lid_rej.value},
                ),
            ]
        )
        for req in (req_a, req_r):
            res = await pg.revalidation.revalidate(req)
            assert res.deliverable is False
            assert res.reason_code == "LISTING_DELETED"
            assert res.telegram_user_id is None

    pg.run(scenario())


def test_corrupted_json_titles_and_payloads_raise_corrupted_state_not_denial(
    pg: _Harness,
) -> None:
    lid = ListingId(uuid4())

    async def scenario() -> None:
        sub_id = await pg.create_and_submit(lid, title="Valid Drill")
        ev_id = await pg.decide(sub_id, reject=True)
        req = RevalidationRequest(
            ev_id,
            NotificationCategory.LISTING_MODERATION_REJECTED,
            OWNER.value,
            lid.value,
            1,
        )

        # Capture the complete valid payload before isolating individual mutations.
        with pg.migrator.connect() as conn:
            original_payload = str(
                conn.execute(
                    text(
                        "SELECT payload::text FROM marketplace.outbox_events "
                        "WHERE event_id = :eid"
                    ),
                    {"eid": ev_id},
                ).scalar_one()
            )

        # Non-string JSONB titles must return NULL via jsonb_typeof -> CorruptedRevalidationStateError.
        for bad_title in (123, True, ["array"], {"nested": "obj"}):
            pg.exec_admin_sql(
                "UPDATE marketplace.listing_submissions "
                "SET content_snapshot = jsonb_set(content_snapshot, '{title}', CAST(:val AS jsonb)) "
                "WHERE submission_id = :sid",
                val=json.dumps(bad_title),
                sid=sub_id.value,
            )
            with pytest.raises(CorruptedRevalidationStateError):
                await pg.revalidation.revalidate(req)

        # Restore valid title and verify baseline deliverability before payload mutations.
        pg.exec_admin_sql(
            "UPDATE marketplace.listing_submissions "
            "SET content_snapshot = jsonb_set(content_snapshot, '{title}', '\"Valid Drill\"'::jsonb) "
            "WHERE submission_id = :sid",
            sid=sub_id.value,
        )
        assert (await pg.revalidation.revalidate(req)).deliverable is True

        # Corrupt payload decision_id / UUID types while preserving all other fields.
        for bad_patch in (
            json.dumps({"decision_id": "not-a-uuid"}),
            json.dumps({"decision_id": f"{uuid4()}\n"}),
            json.dumps(
                {"decision_id": 123, "submission_id": True, "owner_user_id": []}
            ),
        ):
            pg.exec_admin_sql(
                "UPDATE marketplace.outbox_events "
                "SET payload = CAST(:orig AS jsonb) || CAST(:patch AS jsonb) "
                "WHERE event_id = :eid",
                orig=original_payload,
                patch=bad_patch,
                eid=ev_id,
            )
            with pytest.raises(CorruptedRevalidationStateError):
                await pg.revalidation.revalidate(req)

        # Isolate oversized JSONB integer: same complete payload with small int delivers,
        # while a 5,000-digit integer triggers repository decode error translation.
        pg.exec_admin_sql(
            "UPDATE marketplace.outbox_events "
            "SET payload = CAST(:orig AS jsonb) || '{\"extra\": 1}'::jsonb "
            "WHERE event_id = :eid",
            orig=original_payload,
            eid=ev_id,
        )
        assert (await pg.revalidation.revalidate(req)).deliverable is True

        pg.exec_admin_sql(
            "UPDATE marketplace.outbox_events "
            "SET payload = CAST(:orig AS jsonb) || CAST(:patch AS jsonb) "
            "WHERE event_id = :eid",
            orig=original_payload,
            patch='{"extra": ' + ("9" * 5000) + "}",
            eid=ev_id,
        )
        with pytest.raises(
            CorruptedRevalidationStateError, match="Corrupted revalidation snapshot"
        ):
            await pg.revalidation.revalidate(req)

        # Restore exact original valid payload and confirm deliverability before timestamp test.
        pg.exec_admin_sql(
            "UPDATE marketplace.outbox_events SET payload = CAST(:orig AS jsonb) "
            "WHERE event_id = :eid",
            orig=original_payload,
            eid=ev_id,
        )
        assert (await pg.revalidation.revalidate(req)).deliverable is True

        # Unrepresentable PostgreSQL timestamp ('infinity') -> CorruptedRevalidationStateError,
        # not RevalidationStorageUnavailableError.
        pg.exec_admin_sql(
            "UPDATE marketplace.users SET current_terms_accepted_at = 'infinity'::timestamptz "
            "WHERE user_id = :uid",
            uid=OWNER.value,
        )
        with pytest.raises(
            CorruptedRevalidationStateError, match="Corrupted revalidation snapshot"
        ):
            await pg.revalidation.revalidate(req)

    pg.run(scenario())


def test_repeatable_read_readonly_snapshot_isolation_and_non_utc_timezone(
    pg: _Harness,
) -> None:
    lid = ListingId(uuid4())

    async def scenario() -> None:
        sub_id = await pg.create_and_submit(lid, title="Snapshot Drill")
        ev_id = await pg.decide(sub_id, reject=False)
        req = RevalidationRequest(
            ev_id,
            NotificationCategory.LISTING_MODERATION_APPROVED,
            OWNER.value,
            lid.value,
            1,
        )

        # Verify transaction settings, non-UTC normalization, and concurrent snapshot isolation.
        async with pg.uow() as uow:
            session = uow._session
            assert session is not None
            iso = (
                await session.execute(text("SHOW transaction_isolation"))
            ).scalar_one()
            ro = (
                await session.execute(text("SHOW transaction_read_only"))
            ).scalar_one()
            assert iso == "repeatable read"
            assert ro == "on"
            await session.execute(text("SET LOCAL TIME ZONE 'Europe/Bucharest'"))

            snap1 = await uow.revalidation.get_moderation_snapshot(ev_id)
            assert snap1 is not None
            assert snap1.listing_is_active is True
            assert snap1.current_terms_accepted_at is not None
            assert snap1.current_terms_accepted_at == START
            assert snap1.current_terms_accepted_at.tzinfo is UTC

            # Concurrent atomic mutation committed on a separate connection.
            pg.exec_admin_tx(
                [
                    (
                        "UPDATE marketplace.listings SET is_active = false WHERE listing_id = :lid",
                        {"lid": lid.value},
                    ),
                    (
                        "UPDATE marketplace.users SET current_terms_version = NULL, "
                        "current_terms_accepted_at = NULL WHERE user_id = :uid",
                        {"uid": OWNER.value},
                    ),
                ]
            )

            # Same REPEATABLE READ snapshot still sees pre-commit consistent state!
            snap2 = await uow.revalidation.get_moderation_snapshot(ev_id)
            assert snap2 is not None
            assert snap2.listing_is_active is True
            assert snap2.current_terms_version == VERSIONS.terms_version

            # Writes inside read-only transaction fail at PostgreSQL level.
            with pytest.raises(SQLAlchemyError):
                await session.execute(
                    text("UPDATE marketplace.listings SET is_active = true")
                )

        # Fresh UoW sees both committed changes atomically and pooled connection is healthy.
        res_after = await pg.revalidation.revalidate(req)
        assert res_after.deliverable is False
        assert res_after.reason_code == "LEGAL_RECORDS_REQUIRED"

    pg.run(scenario())


def test_unreachable_postgres_raises_retryable_storage_unavailable() -> None:
    bad_engine = create_async_engine(
        "postgresql+psycopg://marketplace_app:bad@127.0.0.1:1/marketplace_test",
        hide_parameters=True,
    )
    sessions = create_session_factory(bad_engine)
    svc = ModerationNotificationRevalidationService(
        lambda: PostgresNotificationRevalidationUnitOfWork(sessions)
    )
    req = RevalidationRequest(
        uuid4(), NotificationCategory.LISTING_MODERATION_APPROVED, uuid4(), uuid4(), 1
    )

    async def scenario() -> None:
        try:
            with pytest.raises(RevalidationStorageUnavailableError):
                await svc.revalidate(req)
        finally:
            await bad_engine.dispose()

    asyncio.run(scenario())
