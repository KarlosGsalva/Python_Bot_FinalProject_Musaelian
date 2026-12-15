"""LST-005–008, AC-LST-05/06 and DB3/DB9–DB11 through the real lifecycle UoW."""

import asyncio
import os
from collections.abc import Awaitable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from pathlib import Path
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import RowMapping, create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from marketplace.db.engine import create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.discovery.domain.location import CityId, GeoPoint
from marketplace.identity.application.bootstrap import SuperModeratorBootstrapService
from marketplace.identity.application.grants import ModeratorGrantService
from marketplace.identity.application.ports import AuthorizationDeniedError
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.permissions import (
    AdminPermission,
    ProtectedSuperModeratorTargetError,
)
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
from marketplace.listings.application.lifecycle_ports import (
    ListingAvailabilityChangeResult,
    ListingEditResult,
)
from marketplace.listings.application.moderation import ListingModerationService
from marketplace.listings.application.moderation_ports import ModerationDecisionResult
from marketplace.listings.application.ports import (
    ConcurrentListingUpdateError,
    ListingAccessDeniedError,
)
from marketplace.listings.application.submission import ListingSubmissionService
from marketplace.listings.domain.eligibility import (
    ListingAdminActionId,
    ListingAdminActionKind,
    ListingLifecycleEventKind,
    ListingStatus,
)
from marketplace.listings.domain.lifecycle import ListingLifecycleStateError
from marketplace.listings.domain.moderation import (
    ModerationConflictError,
    ModerationDecisionId,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import (
    ListingSubmission,
    ModerationListing,
    SubmissionId,
)
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
)
from marketplace.listings.infrastructure.lifecycle_repository import (
    PostgresListingLifecycleRepository,
    PostgresListingLifecycleUnitOfWork,
)
from marketplace.listings.infrastructure.moderation_repository import (
    PostgresModerationRepository,
    PostgresModerationUnitOfWork,
)
from marketplace.listings.infrastructure.submission_repository import (
    PostgresListingSubmissionUnitOfWork,
)
from marketplace.listings.infrastructure.uow import PostgresListingDraftUnitOfWork
from marketplace.outbox.domain import OutboxEvent, OutboxEventId
from marketplace.outbox.infrastructure.repository import PostgresOutboxRepository

pytestmark = pytest.mark.postgres

START = datetime(2026, 12, 15, 9, tzinfo=UTC)
NOW = START + timedelta(hours=1)
LATER = NOW + timedelta(minutes=10)
CREATED = NOW + timedelta(seconds=1)
VERSIONS = RequiredLegalVersions("terms-v2", "privacy-v3")
OWNER, MODERATOR, SAFETY_MOD, OTHER, SUPER_MODERATOR = (
    UserId(UUID(int=i)) for i in range(1, 6)
)
MODERATE = AdminPermission.MODERATE_LISTINGS
SAFETY = AdminPermission.HANDLE_SAFETY_REPORTS
CITY = CityId(UUID(int=20))
MERGED_CITY = CityId(UUID(int=21))
POINT = GeoPoint(Decimal("55.755800"), Decimal("37.617300"))
NEW_POINT = GeoPoint(Decimal("55.760000"), Decimal("37.620000"))
CORRELATION = "lifecycle.test-01"
REASON = "Safety verification required"
TABLES = (
    "listings",
    "listing_photos",
    "listing_admin_audit_records",
    "outbox_events",
)
CLEANUP = text(
    "TRUNCATE marketplace.outbox_events, marketplace.listing_admin_audit_records, "
    "marketplace.listing_moderation_decisions, marketplace.listing_submissions, "
    "marketplace.listing_photos, marketplace.listings, marketplace.city_catalog, "
    "marketplace.permission_audit_records, marketplace.administrative_access_permissions, "
    "marketplace.administrative_access, marketplace.direct_contact_disclosure_events, "
    "marketplace.user_legal_record_events, marketplace.users"
)


def actor(user_id: UserId) -> TrustedTelegramIdentity:
    return TrustedTelegramIdentity(TelegramUserId(user_id.value.int))


class AllowSubmission:
    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        assert key and (max_requests, window_seconds) == (10, 3600)
        return RateLimitDecision(True, max_requests, max_requests - 1, 0)


class Database:
    def __init__(self, engine: AsyncEngine, runner: asyncio.Runner) -> None:
        self.engine = engine
        self.run = runner.run
        self.sessions = create_session_factory(engine)
        self.current_time = NOW
        self.event_ids = count(3000)
        self.audit_ids = count(4000)
        self.decision_ids = count(5000)
        self.submission_ids = count(6000)
        self.lifecycle = ListingLifecycleService(
            self.lifecycle_uow,
            clock=lambda: self.current_time,
            audit_id_factory=lambda: ListingAdminActionId(
                UUID(int=next(self.audit_ids))
            ),
        )
        self.moderation = ListingModerationService(
            self.moderation_uow,
            clock=lambda: self.current_time,
            decision_id_factory=lambda: ModerationDecisionId(
                UUID(int=next(self.decision_ids))
            ),
        )

    def identity_uow(self) -> PostgresIdentityUnitOfWork:
        return PostgresIdentityUnitOfWork(self.sessions, clock=lambda: START)

    def lifecycle_uow(self) -> PostgresListingLifecycleUnitOfWork:
        return PostgresListingLifecycleUnitOfWork(
            self.sessions,
            clock=lambda: CREATED,
            correlation_id=CORRELATION,
            event_id_factory=lambda: OutboxEventId(UUID(int=next(self.event_ids))),
        )

    def moderation_uow(self) -> PostgresModerationUnitOfWork:
        return PostgresModerationUnitOfWork(
            self.sessions,
            clock=lambda: CREATED,
            correlation_id=CORRELATION,
            event_id_factory=lambda: OutboxEventId(UUID(int=next(self.event_ids))),
        )

    async def initialize(self) -> None:
        for user_id in (OWNER, MODERATOR, SAFETY_MOD, OTHER, SUPER_MODERATOR):
            identity = IdentityService(
                self.identity_uow,
                user_id_factory=lambda user_id=user_id: user_id,
                clock=lambda: START,
            )
            await identity.register(
                actor=actor(user_id),
                display_name="Registered user",
                accepted_terms_version=VERSIONS.terms_version,
                acknowledged_privacy_notice_version=VERSIONS.privacy_notice_version,
                required_versions=VERSIONS,
            )
        await SuperModeratorBootstrapService(
            self.identity_uow,
            owner_telegram_user_id=actor(SUPER_MODERATOR).telegram_user_id,
        ).bootstrap()
        await self.change_permission(MODERATOR, MODERATE)
        await self.change_permission(SAFETY_MOD, SAFETY)

    async def change_permission(
        self, target: UserId, permission: AdminPermission, *, revoke: bool = False
    ) -> None:
        service = ModeratorGrantService(self.identity_uow, clock=lambda: NOW)
        change = service.revoke_permissions if revoke else service.grant_permissions
        await change(
            actor=actor(SUPER_MODERATOR),
            target_user_id=target,
            permissions=frozenset({permission}),
            reason="Lifecycle access",
            required_versions=VERSIONS,
        )

    async def create_draft(
        self, listing_id: ListingId, *, owner: UserId = OWNER
    ) -> None:
        service = ListingDraftService(
            lambda: PostgresListingDraftUnitOfWork(self.sessions),
            clock=lambda: START,
            listing_id_factory=lambda: listing_id,
        )
        await service.create_draft(
            actor=actor(owner),
            required_versions=VERSIONS,
            title="Camera kit",
            description="Camera and lens kit",
            rental_terms="Pickup at noon",
            category=ListingCategory.PHOTO_VIDEO,
            price=RentalPrice(Decimal("20.00"), Currency.EUR, RentalPeriodUnit.DAY),
            location=LocationDraftInput(CITY, POINT),
            photos=["second", "first"],
        )

    async def submit(
        self,
        listing_id: ListingId,
        *,
        owner: UserId = OWNER,
        at: datetime = START,
    ) -> ListingSubmission:
        service = ListingSubmissionService(
            lambda: PostgresListingSubmissionUnitOfWork(self.sessions),
            clock=lambda: at,
            submission_id_factory=lambda: SubmissionId(
                UUID(int=next(self.submission_ids))
            ),
            rate_limiter=PreventiveRateLimitService(AllowSubmission()),
        )
        result = await service.submit_listing(
            actor=actor(owner), listing_id=listing_id, required_versions=VERSIONS
        )
        return result.submission

    async def approved(
        self,
        number: int = 101,
        *,
        owner: UserId = OWNER,
        active: bool = True,
    ) -> ListingId:
        listing_id = ListingId(UUID(int=number))
        await self.create_draft(listing_id, owner=owner)
        submission = await self.submit(listing_id, owner=owner, at=START)
        self.current_time = START + timedelta(minutes=5)
        await self.moderation.approve_submission(
            actor=actor(SUPER_MODERATOR if owner == MODERATOR else MODERATOR),
            submission_id=submission.submission_id,
            required_versions=VERSIONS,
        )
        if not active:
            self.current_time = START + timedelta(minutes=10)
            await self.lifecycle.unpublish_listing(
                actor=actor(owner), listing_id=listing_id, required_versions=VERSIONS
            )
        self.current_time = NOW
        return listing_id

    async def sql(self, sql: str, **parameters: object) -> list[RowMapping]:
        async with self.engine.begin() as connection:
            rows = await connection.execute(text(sql), parameters)
            return list(rows.mappings()) if rows.returns_rows else []

    async def snapshot(self) -> list[list[RowMapping]]:
        return [
            await self.sql(f"SELECT xmin, * FROM marketplace.{table} ORDER BY 2")
            for table in TABLES
        ]


@pytest.fixture
def db(database_settings: DatabaseSettings) -> Iterator[Database]:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")
    migrator = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    engine = create_async_engine(
        database_settings.database_url,
        hide_parameters=True,
        isolation_level="SERIALIZABLE",
        connect_args={"options": "-c timezone=Europe/Bucharest"},
    )
    try:
        with migrator.begin() as connection:
            connection.execute(CLEANUP)
            connection.execute(
                text(
                    "INSERT INTO marketplace.city_catalog "
                    "(city_id, country_code, name_ru, region_name, created_at, updated_at) "
                    "VALUES (:c1, 'RU', 'Город', 'Регион', :at, :at), "
                    "(:c2, 'RU', 'Новый город', 'Регион', :at, :at)"
                ),
                {"c1": CITY.value, "c2": MERGED_CITY.value, "at": START},
            )
        with asyncio.Runner() as runner:
            database = Database(engine, runner)
            try:
                runner.run(database.initialize())
                yield database
            finally:
                runner.run(engine.dispose())
    finally:
        try:
            with migrator.begin() as connection:
                connection.execute(CLEANUP)
        finally:
            migrator.dispose()


def migrator_sql(statement: str, **parameters: object) -> None:
    engine = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    try:
        with engine.begin() as connection:
            connection.execute(text(statement), parameters)
    finally:
        engine.dispose()


def assert_availability_event(
    row: RowMapping,
    *,
    listing_id: ListingId,
    owner: UserId,
    content_version: int,
    change_kind: ListingLifecycleEventKind,
    eligible: bool,
    audit_id: ListingAdminActionId | None,
    occurred_at: datetime = NOW,
) -> None:
    assert row["event_type"] == row["routing_key"] == "listing.availability.changed.v1"
    assert row["aggregate_type"] == "LISTING"
    assert row["aggregate_id"] == listing_id.value
    assert row["status"] == "PENDING" and row["publish_attempts"] == 0
    assert row["correlation_id"] == CORRELATION
    assert row["occurred_at"] == occurred_at
    assert row["created_at"] == row["next_attempt_at"] == CREATED
    assert row["payload"] == {
        "event_id": str(row["event_id"]),
        "event_type": "listing.availability.changed.v1",
        "occurred_at": occurred_at.isoformat().replace("+00:00", "Z"),
        "correlation_id": CORRELATION,
        "listing_id": str(listing_id.value),
        "owner_user_id": str(owner.value),
        "content_version": content_version,
        "change_kind": change_kind.value,
        "is_public_eligible": eligible,
        "audit_id": str(audit_id.value) if audit_id is not None else None,
    }


def test_non_material_and_noop_edits_preserve_approval_and_retired_city(
    db: Database,
) -> None:
    async def verify() -> None:
        assert (await db.sql("SHOW timezone"))[0]["TimeZone"] == "Europe/Bucharest"
        listing_id = await db.approved()
        migrator_sql(
            "UPDATE marketplace.city_catalog SET status = 'MERGED', "
            "merged_into_city_id = :target WHERE city_id = :city",
            target=MERGED_CITY.value,
            city=CITY.value,
        )
        events_before = await db.sql("SELECT event_id FROM marketplace.outbox_events")
        contact = ListingContactPreferences(
            ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
        )
        private = await db.lifecycle.edit_own_listing(
            actor=actor(OWNER),
            listing_id=listing_id,
            required_versions=VERSIONS,
            contact_preferences=contact,
        )
        assert not private.is_material_change and private.event_intent is None
        assert private.listing.is_public_eligible
        db.current_time = LATER
        noop = await db.lifecycle.edit_own_listing(
            actor=actor(OWNER),
            listing_id=listing_id,
            required_versions=VERSIONS,
            title="  Camera kit  ",
        )
        assert not noop.is_material_change and noop.event_intent is None
        assert noop.listing.is_public_eligible
        await db.engine.dispose()
        async with db.lifecycle_uow() as uow:
            restored = await uow.lifecycle.get_listing(listing_id)
        assert restored == noop.listing
        assert restored is not None and restored.status is ListingStatus.APPROVED
        assert restored.approved_content_version == restored.content_version == 1
        assert restored.is_active and restored.draft.location is not None
        assert restored.draft.location.city_id == CITY
        assert (
            await db.sql("SELECT event_id FROM marketplace.outbox_events")
            == events_before
        )

    db.run(verify())


@pytest.mark.parametrize("active", [True, False])
def test_material_edit_invalidates_active_and_inactive_approved_listings(
    db: Database, active: bool
) -> None:
    async def verify() -> None:
        listing_id = await db.approved(active=active)
        migrator_sql("TRUNCATE marketplace.outbox_events")
        result = await db.lifecycle.edit_own_listing(
            actor=actor(OWNER),
            listing_id=listing_id,
            required_versions=VERSIONS,
            title="Updated camera kit",
            location=LocationDraftInput(CITY, NEW_POINT),
            photos=["third", "first"],
        )
        assert result.is_material_change and result.event_intent is not None
        assert result.listing.status is ListingStatus.DRAFT
        assert result.listing.content_version == 2
        assert result.listing.approved_content_version is None
        assert not result.listing.is_active and not result.listing.is_public_eligible
        await db.engine.dispose()
        async with db.lifecycle_uow() as uow:
            restored = await uow.lifecycle.get_listing(listing_id)
        assert restored == result.listing
        assert restored is not None and restored.draft.photos == ("third", "first")
        assert restored.draft.location is not None
        assert restored.draft.location.coordinates == NEW_POINT
        (outbox,) = await db.sql("SELECT * FROM marketplace.outbox_events")
        assert_availability_event(
            outbox,
            listing_id=listing_id,
            owner=OWNER,
            content_version=2,
            change_kind=ListingLifecycleEventKind.APPROVAL_INVALIDATED,
            eligible=False,
            audit_id=None,
        )
        with pytest.raises(ListingLifecycleStateError):
            await db.lifecycle.republish_own_listing(
                actor=actor(OWNER), listing_id=listing_id, required_versions=VERSIONS
            )

    db.run(verify())


def test_pending_rejects_edit_and_stale_approval_cannot_approve_resubmitted_edit(
    db: Database,
) -> None:
    async def verify() -> None:
        listing_id = ListingId(UUID(int=102))
        await db.create_draft(listing_id)
        first_sub = await db.submit(listing_id, at=START)
        before = await db.snapshot()
        with pytest.raises(ListingLifecycleStateError):
            await db.lifecycle.edit_own_listing(
                actor=actor(OWNER),
                listing_id=listing_id,
                required_versions=VERSIONS,
                title="Direct pending edit",
            )
        assert await db.snapshot() == before
        await db.moderation.withdraw_own_submission(
            actor=actor(OWNER), listing_id=listing_id, required_versions=VERSIONS
        )
        db.current_time = NOW + timedelta(minutes=1)
        edited = await db.lifecycle.edit_own_listing(
            actor=actor(OWNER),
            listing_id=listing_id,
            required_versions=VERSIONS,
            title="Corrected camera kit",
        )
        assert edited.listing.content_version == 2
        second_sub = await db.submit(listing_id, at=LATER)
        assert second_sub.content_version == 2
        after_resubmit = await db.snapshot()
        db.current_time = LATER + timedelta(minutes=1)
        with pytest.raises(ModerationConflictError):
            await db.moderation.approve_submission(
                actor=actor(MODERATOR),
                submission_id=first_sub.submission_id,
                required_versions=VERSIONS,
            )
        assert await db.snapshot() == after_resubmit

    db.run(verify())


def test_owner_unpublish_republish_idempotency_and_non_owner_denial(
    db: Database,
) -> None:
    async def verify() -> None:
        listing_id = await db.approved()
        migrator_sql("TRUNCATE marketplace.outbox_events")
        before_denied = await db.snapshot()
        with pytest.raises(ListingAccessDeniedError):
            await db.lifecycle.edit_own_listing(
                actor=actor(OTHER),
                listing_id=listing_id,
                required_versions=VERSIONS,
                title="Hijacked title",
            )
        with pytest.raises(ListingAccessDeniedError):
            await db.lifecycle.republish_own_listing(
                actor=actor(OTHER), listing_id=listing_id, required_versions=VERSIONS
            )
        assert await db.snapshot() == before_denied
        noop_active = await db.lifecycle.republish_own_listing(
            actor=actor(OWNER), listing_id=listing_id, required_versions=VERSIONS
        )
        assert noop_active.event_intent is None and await db.snapshot() == before_denied
        unpublished = await db.lifecycle.unpublish_listing(
            actor=actor(OWNER), listing_id=listing_id, required_versions=VERSIONS
        )
        assert unpublished.audit_record is None and unpublished.event_intent is not None
        assert (
            not unpublished.listing.is_active
            and unpublished.listing.status is ListingStatus.APPROVED
        )
        assert unpublished.listing.approved_content_version == 1
        after_unpublish = await db.snapshot()
        noop_inactive = await db.lifecycle.unpublish_listing(
            actor=actor(OWNER), listing_id=listing_id, required_versions=VERSIONS
        )
        assert noop_inactive.event_intent is None
        assert await db.snapshot() == after_unpublish
        db.current_time = LATER
        republished = await db.lifecycle.republish_own_listing(
            actor=actor(OWNER), listing_id=listing_id, required_versions=VERSIONS
        )
        assert republished.listing.is_public_eligible
        assert (
            await db.sql("SELECT * FROM marketplace.listing_admin_audit_records") == []
        )
        events = await db.sql(
            "SELECT * FROM marketplace.outbox_events ORDER BY occurred_at"
        )
        assert len(events) == 2
        assert_availability_event(
            events[0],
            listing_id=listing_id,
            owner=OWNER,
            content_version=1,
            change_kind=ListingLifecycleEventKind.LISTING_UNPUBLISHED,
            eligible=False,
            audit_id=None,
            occurred_at=NOW,
        )
        assert_availability_event(
            events[1],
            listing_id=listing_id,
            owner=OWNER,
            content_version=1,
            change_kind=ListingLifecycleEventKind.LISTING_REPUBLISHED,
            eligible=True,
            audit_id=None,
            occurred_at=LATER,
        )

    db.run(verify())


def test_admin_unpublish_permissions_and_supermoderator_protection(
    db: Database,
) -> None:
    async def verify() -> None:
        listing_id = await db.approved()
        super_listing = await db.approved(103, owner=SUPER_MODERATOR)
        migrator_sql("TRUNCATE marketplace.outbox_events")
        before = await db.snapshot()
        with pytest.raises(AuthorizationDeniedError):
            await db.lifecycle.unpublish_listing(
                actor=actor(SAFETY_MOD),
                listing_id=listing_id,
                reason=REASON,
                required_versions=VERSIONS,
            )
        with pytest.raises(ProtectedSuperModeratorTargetError):
            await db.lifecycle.unpublish_listing(
                actor=actor(MODERATOR),
                listing_id=super_listing,
                reason=REASON,
                required_versions=VERSIONS,
            )
        with pytest.raises(ProtectedSuperModeratorTargetError):
            await db.lifecycle.apply_restriction(
                actor=actor(SAFETY_MOD),
                listing_id=super_listing,
                reason=REASON,
                required_versions=VERSIONS,
            )
        assert await db.snapshot() == before
        result = await db.lifecycle.unpublish_listing(
            actor=actor(MODERATOR),
            listing_id=listing_id,
            reason=f" {REASON} ",
            required_versions=VERSIONS,
        )
        assert result.audit_record is not None and not result.listing.is_active
        (audit,) = await db.sql("SELECT * FROM marketplace.listing_admin_audit_records")
        assert audit["audit_id"] == result.audit_record.audit_id.value
        assert audit["action"] == ListingAdminActionKind.ADMIN_UNPUBLISHED.value
        assert audit["actor_user_id"] == MODERATOR.value
        assert audit["reason"] == REASON and audit["recorded_at"] == NOW
        (outbox,) = await db.sql("SELECT * FROM marketplace.outbox_events")
        assert_availability_event(
            outbox,
            listing_id=listing_id,
            owner=OWNER,
            content_version=1,
            change_kind=ListingLifecycleEventKind.LISTING_UNPUBLISHED,
            eligible=False,
            audit_id=result.audit_record.audit_id,
        )

    db.run(verify())


@pytest.mark.parametrize("admin_id", [MODERATOR, SAFETY_MOD])
def test_restriction_lifecycle_persistence_idempotency_and_authorization(
    db: Database, admin_id: UserId
) -> None:
    async def verify() -> None:
        listing_id = await db.approved()
        draft_id = ListingId(UUID(int=104))
        await db.create_draft(draft_id)
        migrator_sql("TRUNCATE marketplace.outbox_events")
        applied = await db.lifecycle.apply_restriction(
            actor=actor(admin_id),
            listing_id=listing_id,
            reason=REASON,
            required_versions=VERSIONS,
        )
        assert applied.audit_record is not None and applied.listing.is_restricted
        assert not applied.listing.is_public_eligible
        after_apply = await db.snapshot()
        noop_apply = await db.lifecycle.apply_restriction(
            actor=actor(admin_id),
            listing_id=listing_id,
            reason=REASON,
            required_versions=VERSIONS,
        )
        assert noop_apply.audit_record is None and noop_apply.event_intent is None
        assert await db.snapshot() == after_apply
        for unauthorized in (OWNER, OTHER):
            with pytest.raises(AuthorizationDeniedError):
                await db.lifecycle.lift_restriction(
                    actor=actor(unauthorized),
                    listing_id=listing_id,
                    reason=REASON,
                    required_versions=VERSIONS,
                )
        assert await db.snapshot() == after_apply
        with pytest.raises(ListingLifecycleStateError):
            await db.lifecycle.republish_own_listing(
                actor=actor(OWNER), listing_id=listing_id, required_versions=VERSIONS
            )
        db.current_time = NOW + timedelta(minutes=1)
        await db.lifecycle.edit_own_listing(
            actor=actor(OWNER),
            listing_id=listing_id,
            required_versions=VERSIONS,
            title="Restricted edited kit",
        )
        resub = await db.submit(listing_id, at=NOW + timedelta(minutes=2))
        db.current_time = NOW + timedelta(minutes=3)
        approved = await db.moderation.approve_submission(
            actor=actor(MODERATOR),
            submission_id=resub.submission_id,
            required_versions=VERSIONS,
        )
        assert (
            approved.listing.is_restricted and not approved.listing.is_public_eligible
        )
        migrator_sql("TRUNCATE marketplace.outbox_events")
        db.current_time = LATER
        lifted = await db.lifecycle.lift_restriction(
            actor=actor(admin_id),
            listing_id=listing_id,
            reason="Verified safe",
            required_versions=VERSIONS,
        )
        assert lifted.audit_record is not None and lifted.listing.is_public_eligible
        after_lift = await db.snapshot()
        noop_lift = await db.lifecycle.lift_restriction(
            actor=actor(admin_id),
            listing_id=listing_id,
            reason="Verified safe",
            required_versions=VERSIONS,
        )
        assert noop_lift.audit_record is None and noop_lift.event_intent is None
        assert await db.snapshot() == after_lift
        (lifted_event,) = await db.sql("SELECT * FROM marketplace.outbox_events")
        assert_availability_event(
            lifted_event,
            listing_id=listing_id,
            owner=OWNER,
            content_version=2,
            change_kind=ListingLifecycleEventKind.RESTRICTION_LIFTED,
            eligible=True,
            audit_id=lifted.audit_record.audit_id,
            occurred_at=LATER,
        )
        await db.lifecycle.apply_restriction(
            actor=actor(admin_id),
            listing_id=draft_id,
            reason=REASON,
            required_versions=VERSIONS,
        )
        cleared_draft = await db.lifecycle.lift_restriction(
            actor=actor(admin_id),
            listing_id=draft_id,
            reason="Cleared draft",
            required_versions=VERSIONS,
        )
        assert cleared_draft.listing.status is ListingStatus.DRAFT
        assert not cleared_draft.listing.is_active
        assert not cleared_draft.listing.is_public_eligible

    db.run(verify())


async def race[T, U](
    left: Awaitable[T], right: Awaitable[U]
) -> tuple[T | BaseException, U | BaseException]:
    async with asyncio.timeout(10):
        first, second = await asyncio.gather(left, right, return_exceptions=True)
    return first, second


def test_concurrent_material_edit_vs_admin_restriction(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def verify() -> None:
        listing_id = await db.approved()
        migrator_sql("TRUNCATE marketplace.outbox_events")
        save = PostgresListingLifecycleRepository.save_listing
        barrier = asyncio.Barrier(2)

        async def synchronized(
            repo: PostgresListingLifecycleRepository, listing: ModerationListing
        ) -> None:
            await barrier.wait()
            await save(repo, listing)

        monkeypatch.setattr(
            PostgresListingLifecycleRepository, "save_listing", synchronized
        )
        edit_res, restrict_res = await race(
            db.lifecycle.edit_own_listing(
                actor=actor(OWNER),
                listing_id=listing_id,
                required_versions=VERSIONS,
                title="Competing edit",
                photos=["new-photo"],
            ),
            db.lifecycle.apply_restriction(
                actor=actor(SAFETY_MOD),
                listing_id=listing_id,
                reason=REASON,
                required_versions=VERSIONS,
            ),
        )
        audits = await db.sql("SELECT * FROM marketplace.listing_admin_audit_records")
        events = await db.sql("SELECT * FROM marketplace.outbox_events")
        photos = [
            row["file_id"]
            for row in await db.sql(
                "SELECT file_id FROM marketplace.listing_photos ORDER BY position"
            )
        ]
        assert len(events) == 1
        if isinstance(edit_res, ListingEditResult):
            assert isinstance(restrict_res, ConcurrentListingUpdateError)
            assert audits == [] and photos == ["new-photo"]
        else:
            assert isinstance(restrict_res, ListingAvailabilityChangeResult)
            assert isinstance(edit_res, ConcurrentListingUpdateError)
            assert len(audits) == 1 and photos == ["second", "first"]

    db.run(verify())


@pytest.mark.parametrize("restriction_first", [True, False])
def test_concurrent_approval_vs_admin_restriction(
    db: Database, monkeypatch: pytest.MonkeyPatch, restriction_first: bool
) -> None:
    async def verify() -> None:
        listing_id = ListingId(UUID(int=105))
        await db.create_draft(listing_id)
        submission = await db.submit(listing_id, at=START)
        mod_save = PostgresModerationRepository.save_listing
        life_save = PostgresListingLifecycleRepository.save_listing
        barrier = asyncio.Barrier(2)
        first_done = asyncio.Event()

        async def sync_mod(
            repo: PostgresModerationRepository, listing: ModerationListing
        ) -> None:
            await barrier.wait()
            if restriction_first:
                await first_done.wait()
            await mod_save(repo, listing)
            if not restriction_first:
                first_done.set()

        async def sync_life(
            repo: PostgresListingLifecycleRepository, listing: ModerationListing
        ) -> None:
            await barrier.wait()
            if not restriction_first:
                await first_done.wait()
            await life_save(repo, listing)
            if restriction_first:
                first_done.set()

        with monkeypatch.context() as patch:
            patch.setattr(PostgresModerationRepository, "save_listing", sync_mod)
            patch.setattr(PostgresListingLifecycleRepository, "save_listing", sync_life)
            approve_res, restrict_res = await race(
                db.moderation.approve_submission(
                    actor=actor(MODERATOR),
                    submission_id=submission.submission_id,
                    required_versions=VERSIONS,
                ),
                db.lifecycle.apply_restriction(
                    actor=actor(SAFETY_MOD),
                    listing_id=listing_id,
                    reason=REASON,
                    required_versions=VERSIONS,
                ),
            )
        if restriction_first:
            assert isinstance(restrict_res, ListingAvailabilityChangeResult)
            assert isinstance(approve_res, ModerationConflictError)
            assert (
                await db.sql("SELECT * FROM marketplace.listing_moderation_decisions")
            ) == []
            db.current_time = LATER
            subsequent = await db.moderation.approve_submission(
                actor=actor(MODERATOR),
                submission_id=submission.submission_id,
                required_versions=VERSIONS,
            )
            assert subsequent.listing.is_restricted
            assert not subsequent.listing.is_public_eligible
        else:
            assert isinstance(approve_res, ModerationDecisionResult)
            assert isinstance(restrict_res, ConcurrentListingUpdateError)
            assert (
                await db.sql("SELECT * FROM marketplace.listing_admin_audit_records")
            ) == []

    db.run(verify())


async def wait_for_blocked_gate(engine: AsyncEngine) -> None:
    async with engine.connect() as observer:
        while not await observer.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE datname = current_database() AND usename = current_user "
                "AND query LIKE 'SELECT%administrative_access%FOR SHARE%' "
                "AND cardinality(pg_blocking_pids(pid)) > 0)"
            )
        ):
            await observer.rollback()
            await asyncio.sleep(0)


@pytest.mark.parametrize("operation", ["admin_unpublish", "apply_restriction"])
def test_supermoderator_revocation_rolls_back_lifecycle_at_commit_gate(
    db: Database, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    async def verify() -> None:
        listing_id = await db.approved()
        migrator_sql("TRUNCATE marketplace.outbox_events")
        before = await db.snapshot()
        target_mod = MODERATOR if operation == "admin_unpublish" else SAFETY_MOD
        permission = MODERATE if operation == "admin_unpublish" else SAFETY
        locked = asyncio.Event()
        release = asyncio.Event()
        commit = PostgresIdentityUnitOfWork.commit

        async def pause_before_commit(uow: PostgresIdentityUnitOfWork) -> None:
            locked.set()
            await release.wait()
            await commit(uow)

        monkeypatch.setattr(PostgresIdentityUnitOfWork, "commit", pause_before_commit)
        action = (
            db.lifecycle.unpublish_listing
            if operation == "admin_unpublish"
            else db.lifecycle.apply_restriction
        )
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            revoke = tasks.create_task(
                db.change_permission(target_mod, permission, revoke=True)
            )
            await locked.wait()
            op_task = asyncio.ensure_future(
                action(
                    actor=actor(target_mod),
                    listing_id=listing_id,
                    reason=REASON,
                    required_versions=VERSIONS,
                )
            )
            try:
                await wait_for_blocked_gate(db.engine)
                assert not op_task.done()
            finally:
                release.set()
                await revoke
                with pytest.raises(AuthorizationDeniedError):
                    await op_task
        assert await db.snapshot() == before

    db.run(verify())


@pytest.mark.parametrize("fail_at", ["outbox", "commit"])
@pytest.mark.parametrize("mode", ["material_edit", "admin_restriction"])
def test_failed_transaction_rolls_back_listing_photos_audit_and_outbox(
    db: Database, monkeypatch: pytest.MonkeyPatch, fail_at: str, mode: str
) -> None:
    async def verify() -> None:
        listing_id = await db.approved()
        migrator_sql("TRUNCATE marketplace.outbox_events")
        before = await db.snapshot()
        add = PostgresOutboxRepository.add

        async def fail_add(
            repo: PostgresOutboxRepository, event_obj: OutboxEvent
        ) -> None:
            await add(repo, event_obj)
            if fail_at == "outbox":
                raise RuntimeError("Injected outbox failure")

        async def fail_commit(_: PostgresListingLifecycleUnitOfWork) -> None:
            raise RuntimeError("Injected commit failure")

        monkeypatch.setattr(PostgresOutboxRepository, "add", fail_add)
        if fail_at == "commit":
            monkeypatch.setattr(
                PostgresListingLifecycleUnitOfWork, "commit", fail_commit
            )
        with pytest.raises(RuntimeError, match=f"Injected {fail_at} failure"):
            if mode == "material_edit":
                await db.lifecycle.edit_own_listing(
                    actor=actor(OWNER),
                    listing_id=listing_id,
                    required_versions=VERSIONS,
                    title="Rolled back edit",
                    photos=["should-not-persist"],
                )
            else:
                await db.lifecycle.apply_restriction(
                    actor=actor(SAFETY_MOD),
                    listing_id=listing_id,
                    reason=REASON,
                    required_versions=VERSIONS,
                )
        assert await db.snapshot() == before

    db.run(verify())


def test_duplicate_audit_id_translates_to_concurrent_update_error(
    db: Database,
) -> None:
    async def verify() -> None:
        listing_id = await db.approved()
        first = await db.lifecycle.apply_restriction(
            actor=actor(SAFETY_MOD),
            listing_id=listing_id,
            reason=REASON,
            required_versions=VERSIONS,
        )
        assert first.audit_record is not None
        before = await db.snapshot()
        duplicate = replace(first.audit_record, reason="Duplicate audit")
        async with db.lifecycle_uow() as uow:
            with pytest.raises(ConcurrentListingUpdateError):
                await uow.lifecycle.add_admin_audit(duplicate)
        assert await db.snapshot() == before

    db.run(verify())
