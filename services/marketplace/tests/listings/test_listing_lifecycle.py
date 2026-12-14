"""Listing content, availability and administrative transaction behavior."""

import ast
import asyncio
import subprocess
import sys
from collections.abc import Callable
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID

import pytest

from marketplace.discovery.application.catalog import CityCatalogPort
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
    InactiveCityError,
    ListingLocation,
)
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityRepository,
    UnregisteredUserError,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.permissions import (
    ALL_ADMIN_PERMISSIONS,
    AdministrativeAccess,
    AdminPermission,
    ProtectedSuperModeratorTargetError,
    has_administrative_permission,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.application.drafts import LocationDraftInput
from marketplace.listings.application.lifecycle import ListingLifecycleService
from marketplace.listings.application.lifecycle_ports import (
    ListingAvailabilityChangeResult,
)
from marketplace.listings.application.moderation_ports import ModerationAccessRepository
from marketplace.listings.application.ports import (
    ConcurrentListingUpdateError,
    ListingAccessDeniedError,
    ListingNotFoundError,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.lifecycle import (
    ListingAdminActionId,
    ListingAdminActionKind,
    ListingAdminAuditRecord,
    ListingLifecycleEventIntent,
    ListingLifecycleEventKind,
    ListingLifecycleStateError,
    edit_listing_content,
    republish_listing,
    set_listing_restriction,
    unpublish_listing,
)
from marketplace.listings.domain.moderation import (
    approve_listing_submission,
    withdraw_listing_submission,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    ListingValidationError,
    ModerationDecisionId,
    SubmissionId,
)

T0 = datetime(2026, 12, 14, 10, tzinfo=UTC)
T1 = T0 + timedelta(minutes=1)
T2 = T1 + timedelta(minutes=1)
VERSIONS = RequiredLegalVersions("terms-1", "privacy-1")
OWNER = TrustedTelegramIdentity(TelegramUserId(101))
MODERATOR = TrustedTelegramIdentity(TelegramUserId(202))
OWNER_ID = UserId(UUID(int=1))
MODERATOR_ID = UserId(UUID(int=2))
LISTING = ListingId(UUID(int=10))
CITY = CityId(UUID(int=20))
OTHER_CITY = CityId(UUID(int=21))
POINT = GeoPoint(Decimal("55.7558"), Decimal("37.6173"))
MOVED = GeoPoint(Decimal("55.7559"), Decimal("37.6173"))
AUDIT = ListingAdminActionId(UUID(int=30))
SUBMISSION = SubmissionId(UUID(int=40))
MODERATE = AdminPermission.MODERATE_LISTINGS
SAFETY = AdminPermission.HANDLE_SAFETY_REPORTS
WRONG = AdminPermission.MODERATE_REVIEWS
REASON = "  Verified safety concern.  "
UNPUBLISHED = ListingLifecycleEventKind.LISTING_UNPUBLISHED


def approved(*, active: bool = True, restricted: bool = False) -> ModerationListing:
    draft = ListingDraft(
        listing_id=LISTING,
        owner_user_id=OWNER_ID,
        title="Cordless drill",
        created_at=T0,
        updated_at=T0,
        description="Drill with spare battery.",
        rental_terms="Collection only.",
        category=ListingCategory.TOOLS,
        price=RentalPrice(Decimal("1500"), Currency.RUB, RentalPeriodUnit.DAY),
        location=ListingLocation(CITY, POINT),
        photos=("photo-a", "photo-b"),
    )
    return ModerationListing(draft, ListingStatus.APPROVED, 3, 3, active, restricted)


def with_status(listing: ModerationListing, status: ListingStatus) -> ModerationListing:
    return replace(
        listing,
        status=status,
        approved_content_version=None,
        is_active=False,
        active_submission_id=SUBMISSION
        if status is ListingStatus.PENDING_MODERATION
        else None,
    )


def registered(actor: TrustedTelegramIdentity, user_id: UserId) -> RegisteredUser:
    return RegisteredUser(
        user_id=user_id,
        telegram_identity=actor,
        display_name="Test user",
        terms_acceptance=TermsOfServiceAcceptance("terms-1", T0),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("privacy-1", T0),
    )


def supermoderator(user_id: UserId) -> AdministrativeAccess:
    return AdministrativeAccess(user_id, True, ALL_ADMIN_PERMISSIONS)


class MemoryLifecycle:
    def __init__(self, listing: ModerationListing | None) -> None:
        self.listing = listing
        self.users = {
            OWNER.telegram_user_id: registered(OWNER, OWNER_ID),
            MODERATOR.telegram_user_id: registered(MODERATOR, MODERATOR_ID),
        }
        self.grants = {
            MODERATOR_ID: AdministrativeAccess(
                MODERATOR_ID, permissions=frozenset({MODERATE})
            )
        }
        self.catalog = {
            city_id: CityCatalogEntry(city_id, "RU", "Test city", "Test region")
            for city_id in (CITY, OTHER_CITY)
        }
        self.audits: list[ListingAdminAuditRecord] = []
        self.events: list[ListingLifecycleEventIntent] = []
        self.operations: list[str] = []
        self.permission_checks: list[tuple[UserId, AdminPermission]] = []
        self.commit_count = 0
        self.commit_error: Exception | None = None
        self.revoke_before_commit = False
        self.audit_ids = 0
        self.city_reads: list[CityId] = []

    def next_audit_id(self) -> ListingAdminActionId:
        self.audit_ids += 1
        return ListingAdminActionId(UUID(int=AUDIT.value.int + self.audit_ids - 1))

    def service(self) -> ListingLifecycleService:
        return ListingLifecycleService(
            lambda: MemoryUnitOfWork(self),
            clock=lambda: T1,
            audit_id_factory=self.next_audit_id,
        )

    def assert_no_changes(self, original: ModerationListing | None) -> None:
        assert self.listing is original
        assert self.audits == self.events == self.operations == []
        assert self.commit_count == 0


class MemoryUnitOfWork:
    def __init__(self, store: MemoryLifecycle) -> None:
        self.store = store
        identities = create_autospec(IdentityRepository, instance=True, spec_set=True)
        identities.get_by_telegram_user_id.side_effect = store.users.get
        access = create_autospec(
            ModerationAccessRepository, instance=True, spec_set=True
        )
        access.get_by_user_id.side_effect = store.grants.get
        access.require_permission_for_commit.side_effect = self.recheck
        cities = create_autospec(CityCatalogPort, instance=True, spec_set=True)
        cities.get_by_id.side_effect = self.get_city
        self.identities: IdentityRepository = identities
        self.administrative_access: ModerationAccessRepository = access
        self.cities: CityCatalogPort = cities
        self.lifecycle = self
        self.updated: ModerationListing | None = None
        self.audits: list[ListingAdminAuditRecord] = []
        self.events: list[ListingLifecycleEventIntent] = []

    async def __aenter__(self) -> MemoryUnitOfWork:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.rollback()

    def get_city(self, city_id: CityId) -> CityCatalogEntry | None:
        self.store.city_reads.append(city_id)
        return self.store.catalog.get(city_id)

    def recheck(self, actor_id: UserId, permission: AdminPermission) -> None:
        self.store.operations.append("recheck")
        self.store.permission_checks.append((actor_id, permission))
        if self.store.revoke_before_commit:
            del self.store.grants[actor_id]
        if not has_administrative_permission(
            actor_id, self.store.grants.get(actor_id), permission
        ):
            raise AuthorizationDeniedError("Permission was revoked")

    async def get_listing(self, listing_id: ListingId) -> ModerationListing | None:
        listing = self.store.listing
        return listing if listing and listing.listing_id == listing_id else None

    async def save_listing(self, listing: ModerationListing) -> None:
        self.store.operations.append("save")
        self.updated = listing

    async def add_admin_audit(self, audit_record: ListingAdminAuditRecord) -> None:
        self.store.operations.append("audit")
        self.audits.append(audit_record)

    async def add_lifecycle_event(
        self, event_intent: ListingLifecycleEventIntent
    ) -> None:
        self.store.operations.append("event")
        self.events.append(event_intent)

    async def commit(self) -> None:
        self.store.operations.append("commit")
        if self.store.commit_error is not None:
            raise self.store.commit_error
        assert self.updated is not None
        self.store.listing = self.updated
        self.store.audits.extend(self.audits)
        self.store.events.extend(self.events)
        self.store.commit_count += 1

    async def rollback(self) -> None:
        self.updated = None
        self.audits.clear()
        self.events.clear()


def assert_admin_change(
    store: MemoryLifecycle,
    result: ListingAvailabilityChangeResult,
    action: ListingAdminActionKind,
    event: ListingLifecycleEventKind,
    permission: AdminPermission,
) -> None:
    audit = result.audit_record
    assert audit is not None
    assert audit == ListingAdminAuditRecord(
        audit.audit_id, LISTING, MODERATOR_ID, action, REASON.strip(), T1
    )
    assert result.event_intent == ListingLifecycleEventIntent(
        event,
        LISTING,
        OWNER_ID,
        result.listing.content_version,
        result.listing.is_public_eligible,
        T1,
        audit.audit_id,
    )
    assert store.audits[-1] is audit
    assert store.events[-1] is result.event_intent
    assert store.listing is result.listing
    assert store.permission_checks[-1] == (MODERATOR_ID, permission)
    assert store.operations[-5:] == ["save", "audit", "event", "recheck", "commit"]


@pytest.mark.parametrize(
    "change",
    [
        {
            "contact_preferences": ListingContactPreferences(
                ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
            )
        },
        {
            "title": "  Cordless drill ",
            "description": " Drill with spare battery. ",
            "rental_terms": " Collection only. ",
            "category": ListingCategory.TOOLS,
            "price": RentalPrice(
                Decimal("1500.00"), Currency.RUB, RentalPeriodUnit.DAY
            ),
            "location": LocationDraftInput(CITY, POINT),
            "photos": ["photo-a", "photo-b"],
        },
    ],
    ids=["private-contact-preferences", "all-normalized-material-fields-equal"],
)
def test_nonmaterial_approved_edit_preserves_eligibility(
    change: dict[str, Any],
) -> None:
    store = MemoryLifecycle(approved())
    result = asyncio.run(
        store.service().edit_own_listing(
            actor=OWNER, listing_id=LISTING, required_versions=VERSIONS, **change
        )
    )
    assert not result.is_material_change
    assert result.listing.status is ListingStatus.APPROVED
    assert (
        result.listing.content_version == result.listing.approved_content_version == 3
    )
    assert result.listing.is_active and result.listing.is_public_eligible
    assert result.event_intent is None
    assert result.listing.draft.updated_at == T1
    if "contact_preferences" in change:
        assert result.listing.draft.contact_preferences == change["contact_preferences"]
    assert store.listing is result.listing and store.events == []
    assert store.operations == ["save", "commit"]


@pytest.mark.parametrize("active", [True, False], ids=["active", "inactive"])
@pytest.mark.parametrize(
    ("change", "initial_location"),
    [
        ({"title": "Corded drill"}, ListingLocation(CITY, POINT)),
        (
            {"description": "Drill without the spare battery."},
            ListingLocation(CITY, POINT),
        ),
        ({"rental_terms": "Delivery only."}, ListingLocation(CITY, POINT)),
        ({"category": ListingCategory.OTHER}, ListingLocation(CITY, POINT)),
        (
            {"price": RentalPrice(Decimal("1500"), Currency.USD, RentalPeriodUnit.DAY)},
            ListingLocation(CITY, POINT),
        ),
        (
            {"location": LocationDraftInput(OTHER_CITY, POINT)},
            ListingLocation(CITY, POINT),
        ),
        ({"location": LocationDraftInput(CITY, POINT)}, ListingLocation(CITY)),
        ({"location": LocationDraftInput(CITY, MOVED)}, ListingLocation(CITY, POINT)),
        ({"location": LocationDraftInput(CITY)}, ListingLocation(CITY, POINT)),
        ({"location": None}, ListingLocation(CITY, POINT)),
        ({"photos": ("photo-b", "photo-a")}, ListingLocation(CITY, POINT)),
    ],
    ids=[
        "title",
        "description",
        "terms",
        "category",
        "price",
        "city",
        "coordinates-added",
        "coordinates-moved",
        "coordinates-removed",
        "location-removed",
        "photos",
    ],
)
def test_material_edit_invalidates_current_approval(
    active: bool, change: dict[str, Any], initial_location: ListingLocation
) -> None:
    original = approved(active=active)
    original = replace(
        original, draft=replace(original.draft, location=initial_location)
    )
    store = MemoryLifecycle(original)
    result = asyncio.run(
        store.service().edit_own_listing(
            actor=OWNER, listing_id=LISTING, required_versions=VERSIONS, **change
        )
    )
    assert result.is_material_change
    assert result.listing.status is ListingStatus.DRAFT
    assert result.listing.content_version == 4
    assert result.listing.approved_content_version is None
    assert not result.listing.is_active and not result.listing.is_public_eligible
    assert result.event_intent == ListingLifecycleEventIntent(
        ListingLifecycleEventKind.APPROVAL_INVALIDATED, LISTING, OWNER_ID, 4, False, T1
    )
    assert store.listing is result.listing
    assert store.events == [result.event_intent]
    assert store.operations == ["save", "event", "commit"]


@pytest.mark.parametrize("status", [CityStatus.RETIRED, CityStatus.MERGED])
def test_omitted_location_preserves_inactive_catalog_reference(
    status: CityStatus,
) -> None:
    original = approved()
    store = MemoryLifecycle(original)
    store.catalog[CITY] = replace(
        store.catalog[CITY],
        status=status,
        merged_into_city_id=OTHER_CITY if status is CityStatus.MERGED else None,
    )
    service = store.service()
    result = asyncio.run(
        service.edit_own_listing(
            actor=OWNER,
            listing_id=LISTING,
            required_versions=VERSIONS,
            title="New drill",
        )
    )
    assert result.listing.draft.location is original.draft.location
    assert store.city_reads == []
    with pytest.raises(InactiveCityError):
        asyncio.run(
            service.edit_own_listing(
                actor=OWNER,
                listing_id=LISTING,
                required_versions=VERSIONS,
                location=LocationDraftInput(CITY, POINT),
            )
        )
    assert store.listing is result.listing and store.commit_count == 1


@pytest.mark.parametrize("status", [ListingStatus.DRAFT, ListingStatus.REJECTED])
def test_material_edit_of_unapproved_listing(status: ListingStatus) -> None:
    original = with_status(approved(restricted=True), status)
    unchanged, material, event = edit_listing_content(original, updated_at=T1)
    assert unchanged.status is status and not material and event is None
    changed, material, event = edit_listing_content(
        original, updated_at=T1, title="New drill"
    )
    assert changed.status is ListingStatus.DRAFT and changed.content_version == 4
    assert material and event is None and changed.is_restricted


def test_pending_edit_requires_explicit_withdrawal() -> None:
    pending, submission = ModerationListing(approved().draft).submit(
        submission_id=SUBMISSION, submitted_at=T0
    )
    store = MemoryLifecycle(pending)
    with pytest.raises(ListingLifecycleStateError):
        asyncio.run(
            store.service().edit_own_listing(
                actor=OWNER,
                listing_id=LISTING,
                required_versions=VERSIONS,
                location=LocationDraftInput(OTHER_CITY),
                title="New drill",
            )
        )
    store.assert_no_changes(pending)
    assert store.city_reads == []
    withdrawn, _ = withdraw_listing_submission(pending, submission, withdrawn_at=T1)
    updated, material, event = edit_listing_content(
        withdrawn, updated_at=T2, title="New drill"
    )
    assert updated.status is ListingStatus.DRAFT and material and event is None


@pytest.mark.parametrize(
    "change", [{"title": "?"}, {"location": object()}, {"photos": ["same", "same"]}]
)
def test_invalid_edit_preserves_approval(change: dict[str, Any]) -> None:
    original = approved()
    store = MemoryLifecycle(original)
    with pytest.raises(ListingValidationError):
        asyncio.run(
            store.service().edit_own_listing(
                actor=OWNER, listing_id=LISTING, required_versions=VERSIONS, **change
            )
        )
    store.assert_no_changes(original)
    assert original.is_public_eligible


@pytest.mark.parametrize("operation", ["edit_own_listing", "republish_own_listing"])
@pytest.mark.parametrize("grant", [None, MODERATE, "supermoderator"])
def test_owner_only_operations_reject_other_registered_users(
    operation: str, grant: AdminPermission | str | None
) -> None:
    original = approved(active=False)
    store = MemoryLifecycle(original)
    if grant == "supermoderator":
        store.grants[MODERATOR_ID] = supermoderator(MODERATOR_ID)
    elif grant is None:
        store.grants.clear()
    method = getattr(store.service(), operation)
    with pytest.raises(ListingAccessDeniedError):
        asyncio.run(
            method(actor=MODERATOR, listing_id=LISTING, required_versions=VERSIONS)
        )
    store.assert_no_changes(original)


def test_owner_unpublish_and_republish_are_idempotent() -> None:
    original = approved()
    store = MemoryLifecycle(original)
    service = store.service()
    for _ in range(2):
        result = asyncio.run(
            service.unpublish_listing(
                actor=OWNER,
                listing_id=LISTING,
                required_versions=VERSIONS,
                reason="Unused",
            )
        )
        assert result.audit_record is None
    assert result.event_intent is None
    assert result.listing.status is ListingStatus.APPROVED
    assert (
        result.listing.approved_content_version == result.listing.content_version == 3
    )
    assert not result.listing.is_active and not result.listing.is_public_eligible
    assert store.operations == ["save", "event", "commit"]
    assert store.events == [
        ListingLifecycleEventIntent(UNPUBLISHED, LISTING, OWNER_ID, 3, False, T1)
    ]
    for _ in range(2):
        result = asyncio.run(
            service.republish_own_listing(
                actor=OWNER, listing_id=LISTING, required_versions=VERSIONS
            )
        )
        assert result.audit_record is None
    assert result.event_intent is None
    assert result.listing.is_active and result.listing.is_public_eligible
    assert store.operations == ["save", "event", "commit"] * 2
    assert store.events[-1] == ListingLifecycleEventIntent(
        ListingLifecycleEventKind.LISTING_REPUBLISHED, LISTING, OWNER_ID, 3, True, T1
    )
    assert store.audits == store.permission_checks == []
    assert store.audit_ids == 0


@pytest.mark.parametrize("super_actor", [False, True])
def test_admin_unpublish_rechecks_permission_and_audits_once(super_actor: bool) -> None:
    store = MemoryLifecycle(approved())
    if super_actor:
        store.grants[MODERATOR_ID] = supermoderator(MODERATOR_ID)
    service = store.service()
    result = asyncio.run(
        service.unpublish_listing(
            actor=MODERATOR,
            listing_id=LISTING,
            required_versions=VERSIONS,
            reason=REASON,
        )
    )
    assert_admin_change(
        store, result, ListingAdminActionKind.ADMIN_UNPUBLISHED, UNPUBLISHED, MODERATE
    )
    assert result.listing.approved_content_version == 3 and not result.listing.is_active
    repeat = asyncio.run(
        service.unpublish_listing(
            actor=MODERATOR,
            listing_id=LISTING,
            required_versions=VERSIONS,
            reason=REASON,
        )
    )
    assert repeat == ListingAvailabilityChangeResult(result.listing, None, None)
    assert (
        len(store.audits)
        == len(store.events)
        == len(store.permission_checks)
        == store.commit_count
        == 1
    )


@pytest.mark.parametrize(
    "operation", ["unpublish_listing", "apply_restriction", "lift_restriction"]
)
@pytest.mark.parametrize("permission", [None, WRONG])
def test_admin_actions_require_relevant_permissions(
    operation: str, permission: AdminPermission | None
) -> None:
    original = approved(restricted=True)
    store = MemoryLifecycle(original)
    store.grants.clear()
    if permission is not None:
        store.grants[MODERATOR_ID] = AdministrativeAccess(
            MODERATOR_ID, permissions=frozenset({permission})
        )
    with pytest.raises(AuthorizationDeniedError):
        asyncio.run(
            getattr(store.service(), operation)(
                actor=MODERATOR,
                listing_id=LISTING,
                required_versions=VERSIONS,
                reason=REASON,
            )
        )
    store.assert_no_changes(original)


def test_safety_permission_alone_does_not_authorize_unpublishing() -> None:
    original = approved()
    store = MemoryLifecycle(original)
    store.grants[MODERATOR_ID] = AdministrativeAccess(
        MODERATOR_ID, permissions=frozenset({SAFETY})
    )
    with pytest.raises(AuthorizationDeniedError):
        asyncio.run(
            store.service().unpublish_listing(
                actor=MODERATOR,
                listing_id=LISTING,
                required_versions=VERSIONS,
                reason=REASON,
            )
        )
    store.assert_no_changes(original)


@pytest.mark.parametrize(
    "operation", ["unpublish_listing", "apply_restriction", "lift_restriction"]
)
def test_supermoderator_target_is_protected(operation: str) -> None:
    original = approved(restricted=operation == "lift_restriction")
    store = MemoryLifecycle(original)
    store.grants[OWNER_ID] = supermoderator(OWNER_ID)
    with pytest.raises(ProtectedSuperModeratorTargetError):
        asyncio.run(
            getattr(store.service(), operation)(
                actor=MODERATOR,
                listing_id=LISTING,
                required_versions=VERSIONS,
                reason=REASON,
            )
        )
    store.assert_no_changes(original)
    assert store.audit_ids == 0


@pytest.mark.parametrize(
    "status",
    [ListingStatus.DRAFT, ListingStatus.PENDING_MODERATION, ListingStatus.REJECTED],
)
def test_unapproved_listings_cannot_be_unpublished_or_republished(
    status: ListingStatus,
) -> None:
    original = with_status(approved(), status)
    store = MemoryLifecycle(original)
    service = store.service()
    for command in (service.unpublish_listing, service.republish_own_listing):
        with pytest.raises(ListingLifecycleStateError):
            asyncio.run(
                command(actor=OWNER, listing_id=LISTING, required_versions=VERSIONS)
            )
    store.assert_no_changes(original)


@pytest.mark.parametrize(
    "original",
    [
        approved(restricted=True),
        approved(active=False, restricted=True),
        replace(approved(active=False), approved_content_version=2),
        replace(approved(active=False), approved_content_version=None),
    ],
    ids=[
        "active-restricted",
        "inactive-restricted",
        "stale-approval",
        "missing-approval",
    ],
)
def test_republication_checks_current_approval_and_restriction(
    original: ModerationListing,
) -> None:
    store = MemoryLifecycle(original)
    with pytest.raises(ListingLifecycleStateError):
        asyncio.run(
            store.service().republish_own_listing(
                actor=OWNER, listing_id=LISTING, required_versions=VERSIONS
            )
        )
    store.assert_no_changes(original)


@pytest.mark.parametrize("permission", [MODERATE, SAFETY, "supermoderator"])
def test_administrative_restrictions_change_eligibility_and_are_idempotent(
    permission: AdminPermission | str,
) -> None:
    store = MemoryLifecycle(approved())
    if isinstance(permission, AdminPermission):
        store.grants[MODERATOR_ID] = AdministrativeAccess(
            MODERATOR_ID, permissions=frozenset({permission})
        )
    else:
        store.grants[MODERATOR_ID] = supermoderator(MODERATOR_ID)
    granted = SAFETY if permission is SAFETY else MODERATE
    service = store.service()
    result = asyncio.run(
        service.apply_restriction(
            actor=MODERATOR,
            listing_id=LISTING,
            required_versions=VERSIONS,
            reason=REASON,
        )
    )
    assert_admin_change(
        store,
        result,
        ListingAdminActionKind.RESTRICTION_APPLIED,
        ListingLifecycleEventKind.RESTRICTION_APPLIED,
        granted,
    )
    assert (
        result.listing.is_restricted
        and result.listing.is_active
        and not result.listing.is_public_eligible
    )
    assert asyncio.run(
        service.apply_restriction(
            actor=MODERATOR,
            listing_id=LISTING,
            required_versions=VERSIONS,
            reason=REASON,
        )
    ) == ListingAvailabilityChangeResult(result.listing, None, None)
    result = asyncio.run(
        service.lift_restriction(
            actor=MODERATOR,
            listing_id=LISTING,
            required_versions=VERSIONS,
            reason=REASON,
        )
    )
    assert_admin_change(
        store,
        result,
        ListingAdminActionKind.RESTRICTION_LIFTED,
        ListingLifecycleEventKind.RESTRICTION_LIFTED,
        granted,
    )
    assert not result.listing.is_restricted and result.listing.is_public_eligible
    assert asyncio.run(
        service.lift_restriction(
            actor=MODERATOR,
            listing_id=LISTING,
            required_versions=VERSIONS,
            reason=REASON,
        )
    ) == ListingAvailabilityChangeResult(result.listing, None, None)
    assert (
        len(store.audits)
        == len(store.events)
        == len(store.permission_checks)
        == store.commit_count
        == 2
    )
    assert store.audits[0].audit_id != store.audits[1].audit_id


def test_restriction_survives_edit_resubmission_and_approval() -> None:
    restricted, _, _ = set_listing_restriction(
        approved(),
        restricted=True,
        audit_id=AUDIT,
        moderator_user_id=MODERATOR_ID,
        reason=REASON,
        recorded_at=T0,
    )
    edited, material, event = edit_listing_content(
        restricted, updated_at=T1, title="New drill"
    )
    assert material and event is not None and edited.is_restricted
    pending, submission = edited.submit(submission_id=SUBMISSION, submitted_at=T1)
    assert pending.is_restricted and not pending.is_public_eligible
    revised, _, _, _ = approve_listing_submission(
        pending,
        submission,
        decision_id=ModerationDecisionId(UUID(int=50)),
        moderator_user_id=MODERATOR_ID,
        decided_at=T2,
    )
    assert (
        revised.is_restricted and revised.is_active and not revised.is_public_eligible
    )
    assert revised.approved_content_version == revised.content_version == 4
    with pytest.raises(ListingLifecycleStateError):
        republish_listing(revised, republished_at=T2)


@pytest.mark.parametrize(
    "original",
    [
        approved(active=False, restricted=True),
        with_status(approved(restricted=True), ListingStatus.DRAFT),
    ],
)
def test_lifting_neither_approves_nor_activates(original: ModerationListing) -> None:
    store = MemoryLifecycle(original)
    result = asyncio.run(
        store.service().lift_restriction(
            actor=MODERATOR,
            listing_id=LISTING,
            required_versions=VERSIONS,
            reason=REASON,
        )
    )
    assert not result.listing.is_restricted and not result.listing.is_public_eligible
    assert result.listing.status is original.status and not result.listing.is_active
    assert result.listing.approved_content_version == original.approved_content_version


@pytest.mark.parametrize(
    "reason",
    [
        None,
        "",
        "  ",
        "x" * 501,
        "text\n",
        "two\rlines",
        "\x00",
        "\ttext",
        "\u2028",
        "\u2029",
        "\ud800",
    ],
)
@pytest.mark.parametrize(
    "operation", ["unpublish_listing", "apply_restriction", "lift_restriction"]
)
def test_admin_reason_is_required_and_validated(
    operation: str, reason: str | None
) -> None:
    original = approved(restricted=operation == "lift_restriction")
    store = MemoryLifecycle(original)
    with pytest.raises(ListingValidationError):
        asyncio.run(
            getattr(store.service(), operation)(
                actor=MODERATOR,
                listing_id=LISTING,
                required_versions=VERSIONS,
                reason=reason,
            )
        )
    store.assert_no_changes(original)


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"claimed_telegram_user_id": 404}, ActorMismatchError),
        (
            {"actor": TrustedTelegramIdentity(TelegramUserId(404))},
            UnregisteredUserError,
        ),
        (
            {"required_versions": RequiredLegalVersions("terms-2", "privacy-1")},
            AuthorizationDeniedError,
        ),
        ({"actor": object()}, IdentityValidationError),
        ({"required_versions": object()}, IdentityValidationError),
        ({"listing_id": object()}, ListingValidationError),
        ({"listing_id": ListingId(UUID(int=404))}, ListingNotFoundError),
    ],
)
@pytest.mark.parametrize(
    "operation",
    [
        "edit_own_listing",
        "unpublish_listing",
        "republish_own_listing",
        "apply_restriction",
        "lift_restriction",
    ],
)
def test_lifecycle_commands_preserve_authorization_errors(
    overrides: dict[str, Any], error: type[Exception], operation: str
) -> None:
    original = approved()
    store = MemoryLifecycle(original)
    options = {
        "actor": MODERATOR if "restriction" in operation else OWNER,
        "listing_id": LISTING,
        "required_versions": VERSIONS,
    } | overrides
    if "restriction" in operation:
        options["reason"] = REASON
    with pytest.raises(error):
        asyncio.run(getattr(store.service(), operation)(**options))
    store.assert_no_changes(original)


@pytest.mark.parametrize(
    "operation", ["unpublish_listing", "apply_restriction", "lift_restriction"]
)
def test_revocation_before_commit_rolls_back_state_audit_and_event(
    operation: str,
) -> None:
    original = approved(restricted=operation == "lift_restriction")
    store = MemoryLifecycle(original)
    store.revoke_before_commit = True
    with pytest.raises(AuthorizationDeniedError, match="revoked"):
        asyncio.run(
            getattr(store.service(), operation)(
                actor=MODERATOR,
                listing_id=LISTING,
                required_versions=VERSIONS,
                reason=REASON,
            )
        )
    assert store.operations == ["save", "audit", "event", "recheck"]
    assert store.listing is original
    assert store.audits == store.events == []
    assert store.commit_count == 0


@pytest.mark.parametrize("error", [RuntimeError, ConcurrentListingUpdateError])
@pytest.mark.parametrize("operation", ["edit_own_listing", "apply_restriction"])
def test_commit_failure_rolls_back_staged_writes(
    operation: str, error: type[Exception]
) -> None:
    original = approved()
    store = MemoryLifecycle(original)
    store.commit_error = error("Injected failure")
    if operation == "edit_own_listing":
        command = store.service().edit_own_listing(
            actor=OWNER,
            listing_id=LISTING,
            required_versions=VERSIONS,
            title="New drill",
        )
    else:
        command = store.service().apply_restriction(
            actor=MODERATOR,
            listing_id=LISTING,
            required_versions=VERSIONS,
            reason=REASON,
        )
    with pytest.raises(error, match="Injected failure"):
        asyncio.run(command)
    assert store.listing is original and store.commit_count == 0
    assert store.audits == store.events == []
    assert store.operations[-1] == "commit"


def test_core_imports_without_site_packages() -> None:
    source = Path(__file__).resolve().parents[2] / "src"
    names = (
        "marketplace.listings.domain.lifecycle",
        "marketplace.listings.application.lifecycle_ports",
        "marketplace.listings.application.lifecycle",
    )
    script = (
        "from importlib import import_module; import sys; "
        "sys.path.insert(0, sys.argv[1]); "
        "[import_module(name) for name in sys.argv[2:]]"
    )
    subprocess.run(
        [sys.executable, "-E", "-B", "-S", "-c", script, str(source), *names],
        check=True,
    )
    for name in names:
        module = source.joinpath(*name.split(".")).with_suffix(".py")
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                assert node.module is not None
                imports = [node.module]
            else:
                continue
            for imported in imports:
                parts = imported.split(".")
                assert not {"infrastructure", "http", "db", "redis"}.intersection(parts)
                assert parts[0] == "marketplace" or parts[0] in sys.stdlib_module_names


@pytest.mark.parametrize("reason", [" x ", " " + "x" * 500 + " "])
def test_audit_reason_bounds_and_immutability(reason: str) -> None:
    audit = ListingAdminAuditRecord(
        AUDIT,
        LISTING,
        MODERATOR_ID,
        ListingAdminActionKind.ADMIN_UNPUBLISHED,
        reason,
        T1,
    )
    assert audit.reason == reason.strip()
    assert "reason=" not in repr(audit)
    mutable_view: Any = audit
    with pytest.raises(FrozenInstanceError):
        mutable_view.reason = "changed"


@pytest.mark.parametrize(
    "change",
    [
        {"audit_id": object()},
        {"listing_id": object()},
        {"actor_user_id": object()},
        {"action": "ADMIN_UNPUBLISHED"},
        {"reason": 123},
        {"recorded_at": T1.replace(tzinfo=None)},
    ],
)
def test_audit_rejects_invalid_values(change: dict[str, Any]) -> None:
    original = ListingAdminAuditRecord(
        AUDIT,
        LISTING,
        MODERATOR_ID,
        ListingAdminActionKind.ADMIN_UNPUBLISHED,
        REASON,
        T1,
    )
    with pytest.raises(ListingValidationError):
        replace(original, **change)


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "LISTING_UNPUBLISHED"},
        {"listing_id": object()},
        {"owner_user_id": object()},
        {"content_version": True},
        {"content_version": 0},
        {"is_public_eligible": 1},
        {"occurred_at": T1.replace(tzinfo=None)},
        {"audit_id": AUDIT.value},
    ],
)
def test_event_rejects_invalid_values(change: dict[str, Any]) -> None:
    original = ListingLifecycleEventIntent(UNPUBLISHED, LISTING, OWNER_ID, 3, False, T1)
    with pytest.raises(ListingValidationError):
        replace(original, **change)


def test_action_id_requires_a_uuid() -> None:
    invalid_id: Any = str(AUDIT.value)
    with pytest.raises(ListingValidationError):
        ListingAdminActionId(invalid_id)


@pytest.mark.parametrize(
    ("transition", "options", "timestamp_name"),
    [
        (edit_listing_content, {}, "updated_at"),
        (unpublish_listing, {}, "unpublished_at"),
        (republish_listing, {}, "republished_at"),
        (
            set_listing_restriction,
            {
                "restricted": True,
                "audit_id": AUDIT,
                "moderator_user_id": MODERATOR_ID,
                "reason": REASON,
            },
            "recorded_at",
        ),
    ],
)
@pytest.mark.parametrize(
    ("listing", "timestamp"),
    [
        (object(), T1),
        (approved(), T0 - timedelta(seconds=1)),
        (approved(), T1.replace(tzinfo=None)),
        (approved(), "2026-12-14"),
    ],
)
def test_transitions_require_valid_listing_and_nondecreasing_utc_time(
    transition: Callable[..., object],
    options: dict[str, Any],
    timestamp_name: str,
    listing: object,
    timestamp: object,
) -> None:
    with pytest.raises(ListingValidationError):
        transition(listing, **options, **{timestamp_name: timestamp})


@pytest.mark.parametrize(
    "options",
    [
        {"admin_actor_id": MODERATOR_ID, "reason": REASON},
        {"audit_id": AUDIT},
        {"reason": REASON},
    ],
)
def test_unpublish_requires_consistent_audit_arguments(options: dict[str, Any]) -> None:
    with pytest.raises(ListingValidationError):
        unpublish_listing(approved(), unpublished_at=T1, **options)


def test_restriction_requires_strict_boolean() -> None:
    invalid_flag: Any = 1
    with pytest.raises(ListingValidationError):
        set_listing_restriction(
            approved(),
            restricted=invalid_flag,
            audit_id=AUDIT,
            moderator_user_id=MODERATOR_ID,
            reason=REASON,
            recorded_at=T1,
        )
