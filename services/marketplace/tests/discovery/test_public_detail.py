"""Public detail reads from direct and historical links (SRC-001, SRC-007)."""

from asyncio import run
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.application.detail import (
    DetailSnapshot,
    DetailUnavailableError,
    ListingDetail,
    PublicListingDetail,
)
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
    ListingLocation,
)
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    UnregisteredUserError,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.lifecycle import edit_listing_content
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    ListingValidationError,
    SubmissionId,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACTOR = TrustedTelegramIdentity(TelegramUserId(123))
USER = RegisteredUser(
    user_id=UserId(UUID(int=1)),
    telegram_identity=ACTOR,
    display_name="Alex",
    terms_acceptance=TermsOfServiceAcceptance("1", NOW),
    privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("2", NOW),
)
CITY = CityCatalogEntry(CityId(UUID(int=2)), "RU", "Киров", "Кировская область")
TARGET = ListingId(UUID(int=3))
DRAFT = ListingDraft(
    listing_id=TARGET,
    owner_user_id=UserId(UUID(int=4)),
    title="Camera",
    description="Blue digital camera",
    rental_terms="Return with battery",
    category=ListingCategory.PHOTO_VIDEO,
    price=RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
    location=ListingLocation(CITY.city_id, GeoPoint(Decimal("58.6"), Decimal("49.6"))),
    contact_preferences=ListingContactPreferences(
        ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
    ),
    photos=("opaque-b", "opaque-a"),
    created_at=NOW,
    updated_at=NOW + timedelta(hours=1),
)
LISTING = ModerationListing(DRAFT, ListingStatus.APPROVED, 2, 2, is_active=True)
CURRENT = DetailSnapshot(LISTING, CITY, duplicate_city_name=True)


class Reads:
    def __init__(self) -> None:
        self.user: RegisteredUser | None = USER
        self.allowed = True
        self.within_limit = True
        self.snapshot: DetailSnapshot | None = CURRENT
        self.calls: list[str] = []
        self.failure: str | None = None
        self.service = PublicListingDetail(
            identities=self,
            access=self,
            listings=self,
            limits=self,
            required_versions=RequiredLegalVersions("1", "2"),
        )

    def record(self, operation: str) -> None:
        self.calls.append(operation)
        if self.failure == operation:
            raise RuntimeError("private backend details")

    async def allow_detail(self, actor: TrustedTelegramIdentity) -> bool:
        assert actor == ACTOR
        self.record("limit")
        return self.within_limit

    async def get_by_telegram_user_id(
        self, actor_id: TelegramUserId
    ) -> RegisteredUser | None:
        assert actor_id == ACTOR.telegram_user_id
        self.record("identity")
        return self.user

    async def may_view_detail(self, user_id: UserId, listing_id: ListingId) -> bool:
        assert user_id == USER.user_id and listing_id == TARGET
        self.record("access")
        return self.allowed

    async def fetch(self, listing_id: ListingId) -> DetailSnapshot | None:
        assert listing_id == TARGET
        self.record("query")
        return self.snapshot

    def open(self) -> ListingDetail | None:
        return run(self.service.execute(actor=ACTOR, listing_id=TARGET))


def test_direct_open_returns_only_current_public_fields() -> None:
    reads = Reads()
    detail = reads.open()
    assert reads.calls == ["limit", "identity", "access", "query"]
    assert detail is not None
    assert {field.name: getattr(detail, field.name) for field in fields(detail)} == {
        "listing_id": TARGET,
        "title": "Camera",
        "description": "Blue digital camera",
        "rental_terms": "Return with battery",
        "category": ListingCategory.PHOTO_VIDEO,
        "price": RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
        "city_label": "Киров, Кировская область",
        "photo_positions": (0, 1),
        "contact_mode": ListingContactMode.IN_BOT_AND_DIRECT,
        "created_at": NOW,
        "updated_at": NOW + timedelta(hours=1),
    }


@pytest.mark.parametrize(
    "snapshot",
    [
        None,
        DetailSnapshot(ModerationListing(replace(DRAFT, location=None)), None, False),
        DetailSnapshot(
            ModerationListing(
                DRAFT,
                ListingStatus.PENDING_MODERATION,
                active_submission_id=SubmissionId(UUID(int=5)),
            ),
            CITY,
            True,
        ),
        DetailSnapshot(ModerationListing(DRAFT, ListingStatus.REJECTED), CITY, True),
        replace(CURRENT, listing=replace(LISTING, is_active=False)),
        replace(CURRENT, listing=replace(LISTING, is_restricted=True)),
        replace(CURRENT, listing=replace(LISTING, approved_content_version=1)),
        replace(CURRENT, listing=replace(LISTING, approved_content_version=None)),
    ],
)
def test_stale_links_have_one_unavailable_result(
    snapshot: DetailSnapshot | None,
) -> None:
    reads = Reads()
    assert reads.open() is not None
    reads.snapshot = snapshot
    assert reads.open() is None
    assert reads.calls == ["limit", "identity", "access", "query"] * 2


def test_material_edit_never_falls_back_to_old_approval() -> None:
    reads = Reads()
    assert reads.open() is not None
    edited, _, _ = edit_listing_content(
        LISTING, updated_at=NOW + timedelta(days=1), title="New camera", photos=()
    )
    reads.snapshot = replace(CURRENT, listing=edited)
    assert reads.open() is None
    approved = replace(
        edited,
        status=ListingStatus.APPROVED,
        approved_content_version=3,
        is_active=True,
    )
    reads.snapshot = DetailSnapshot(
        approved, replace(CITY, status=CityStatus.RETIRED), False
    )
    result = reads.open()
    assert result is not None and result.title == "New camera"
    assert result.photo_positions == ()
    assert result.city_label == "Киров"


@pytest.mark.parametrize(
    "user",
    [
        None,
        replace(USER, terms_acceptance=None),
        replace(USER, terms_acceptance=TermsOfServiceAcceptance("old", NOW)),
        replace(USER, privacy_notice_acknowledgment=None),
        replace(
            USER, privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("1", NOW)
        ),
    ],
)
def test_rechecks_registration_and_both_legal_records(
    user: RegisteredUser | None,
) -> None:
    reads = Reads()
    assert reads.open() is not None
    reads.calls.clear()
    reads.user = user
    with pytest.raises(
        UnregisteredUserError if user is None else AuthorizationDeniedError
    ):
        reads.open()
    assert reads.calls == ["limit", "identity"]


@pytest.mark.parametrize("allowed", [False, None, 1])
def test_rechecks_permission_before_query(allowed: object) -> None:
    reads = Reads()
    assert reads.open() is not None
    reads.calls.clear()
    reads.allowed = cast(bool, allowed)
    with pytest.raises(AuthorizationDeniedError):
        reads.open()
    assert reads.calls == ["limit", "identity", "access"]


def test_invalid_requests_never_touch_ports() -> None:
    reads = Reads()
    execute = reads.service.execute
    with pytest.raises(IdentityValidationError):
        run(execute(actor=cast(TrustedTelegramIdentity, 123), listing_id=TARGET))
    with pytest.raises(ActorMismatchError):
        run(execute(actor=ACTOR, listing_id=TARGET, claimed_telegram_user_id=456))
    with pytest.raises(ListingValidationError):
        run(execute(actor=ACTOR, listing_id=cast(ListingId, TARGET.value)))
    assert not reads.calls


@pytest.mark.parametrize("failure", ["limit", "identity", "access", "query"])
def test_failed_checks_are_sanitized_and_stop_work(failure: str) -> None:
    reads = Reads()
    reads.failure = failure
    with pytest.raises(DetailUnavailableError) as error:
        reads.open()
    assert "private" not in str(error.value)
    assert error.value.__suppress_context__
    assert reads.calls[-1] == failure


@pytest.mark.parametrize(
    "snapshot",
    [
        replace(
            CURRENT,
            listing=replace(
                LISTING, draft=replace(DRAFT, listing_id=ListingId(UUID(int=6)))
            ),
        ),
        replace(CURRENT, listing=replace(LISTING, draft=replace(DRAFT, price=None))),
        replace(CURRENT, city=None),
        replace(CURRENT, city=replace(CITY, city_id=CityId(UUID(int=7)))),
        replace(CURRENT, duplicate_city_name=cast(bool, 1)),
        cast(DetailSnapshot, object()),
    ],
)
def test_inconsistent_query_never_exposes_partial_content(
    snapshot: DetailSnapshot,
) -> None:
    reads = Reads()
    reads.snapshot = snapshot
    with pytest.raises(DetailUnavailableError):
        reads.open()


def test_exhausted_detail_quota_prevents_reads() -> None:
    reads = Reads()
    reads.within_limit = False
    with pytest.raises(AuthorizationDeniedError):
        reads.open()
    assert reads.calls == ["limit"]


def test_reopen_refreshes_contact_mode_and_catalog_without_a_new_version() -> None:
    reads = Reads()
    assert reads.open() is not None
    changed = replace(
        DRAFT,
        contact_preferences=ListingContactPreferences(),
        updated_at=NOW + timedelta(days=1),
    )
    reads.snapshot = DetailSnapshot(
        replace(LISTING, draft=changed), replace(CITY, name_ru="Новое имя"), False
    )
    result = reads.open()
    assert result is not None
    assert result.contact_mode is ListingContactMode.IN_BOT_ONLY
    assert result.city_label == "Новое имя"
    assert result.updated_at == changed.updated_at


def test_wrong_identity_record_stops_before_permission_check() -> None:
    reads = Reads()
    reads.user = replace(
        USER, telegram_identity=TrustedTelegramIdentity(TelegramUserId(456))
    )
    with pytest.raises(DetailUnavailableError):
        reads.open()
    assert reads.calls == ["limit", "identity"]
