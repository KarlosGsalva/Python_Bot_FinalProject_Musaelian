from asyncio import run
from collections.abc import Awaitable, Callable, Collection
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from pathlib import Path
from runpy import run_path
from typing import Protocol, TypedDict, cast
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
    LocationValidationError,
    UnknownCityError,
)
from marketplace.identity.application.authorization import AuthorizationService
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityUnitOfWork,
    UnregisteredUserError,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.permissions import (
    AdministrativeAccess,
    AdminPermission,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.application.drafts import (
    ListingDraftService,
    LocationDraftInput,
)
from marketplace.listings.application.ports import (
    ConcurrentListingUpdateError,
    ListingAccessDeniedError,
    ListingDraftUnitOfWork,
    ListingNotFoundError,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import (
    LISTING_UNSET,
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    ListingValidationError,
)

NOW = datetime(2026, 12, 13, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
OWNER = TrustedTelegramIdentity(TelegramUserId(123))
OTHER = TrustedTelegramIdentity(TelegramUserId(456))
REQUIRED = RequiredLegalVersions("terms-v2", "privacy-v3")
STALE = RequiredLegalVersions("terms-v3", "privacy-v3")
PRICE = RentalPrice(Decimal("0"), Currency.RUB, RentalPeriodUnit.DAY)
POINT = GeoPoint(Decimal("52.339321"), Decimal("35.351123"))
CITY = CityCatalogEntry(
    CityId(UUID(int=100)),
    "RU",
    "Железногорск",
    "Курская область",
    center=POINT,
    max_radius_km=10,
)
OTHER_CITY = CityCatalogEntry(CityId(UUID(int=101)), "RU", "Курск", "Курская область")
RETIRED = replace(OTHER_CITY, city_id=CityId(UUID(int=102)), status=CityStatus.RETIRED)
MERGED = replace(
    OTHER_CITY,
    city_id=CityId(UUID(int=103)),
    status=CityStatus.MERGED,
    merged_into_city_id=CITY.city_id,
)
MISSING_LISTING = ListingId(UUID(int=999))

# Pytest's importlib mode leaves the test directories off the import path.
TESTS = Path(__file__).parent.parent
in_memory_identity = run_path(str(TESTS / "identity" / "in_memory.py"))[
    "InMemoryIdentityUnitOfWork"
]
in_memory_catalog = run_path(str(TESTS / "discovery" / "in_memory.py"))[
    "InMemoryCityCatalog"
]
in_memory_listings = run_path(str(Path(__file__).with_name("in_memory.py")))[
    "InMemoryListingDraftUnitOfWork"
]


class AuthorizationArguments(TypedDict):
    actor: TrustedTelegramIdentity
    required_versions: RequiredLegalVersions
    claimed_telegram_user_id: int | None


class ObservableUnitOfWork(ListingDraftUnitOfWork, Protocol):
    commits: int


def registered(actor: TrustedTelegramIdentity, number: int) -> RegisteredUser:
    return RegisteredUser(
        user_id=UserId(UUID(int=number)),
        telegram_identity=actor,
        display_name="Registered user",
        terms_acceptance=TermsOfServiceAcceptance(REQUIRED.terms_version, NOW),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            REQUIRED.privacy_notice_version, NOW
        ),
    )


class DraftFixture:
    def __init__(self) -> None:
        self.owner = registered(OWNER, 1)
        self.other = registered(OTHER, 2)
        self.users = {
            OWNER.telegram_user_id: self.owner,
            OTHER.telegram_user_id: self.other,
        }
        self.access = {
            self.other.user_id: AdministrativeAccess(
                self.other.user_id,
                permissions=frozenset({AdminPermission.MODERATE_LISTINGS}),
            )
        }
        self.cities = {
            city.city_id: city for city in (CITY, OTHER_CITY, RETIRED, MERGED)
        }
        self.drafts: dict[ListingId, ListingDraft] = {}
        self.units: list[ObservableUnitOfWork] = []
        self.before_save: Callable[[], Awaitable[None]] | None = None
        self.fail_on_commit = False
        self.now = NOW
        ids = count(1)
        self.service = ListingDraftService(
            self.new_unit,
            clock=lambda: self.now,
            listing_id_factory=lambda: ListingId(UUID(int=next(ids))),
        )

    def identity_unit(self) -> IdentityUnitOfWork:
        return in_memory_identity(self.users, administrative_access=self.access)

    def new_unit(self) -> ObservableUnitOfWork:
        catalog: CityCatalogPort = in_memory_catalog(tuple(self.cities.values()))
        unit: ObservableUnitOfWork = in_memory_listings(
            self.identity_unit(),
            catalog,
            self.drafts,
            before_save=self.before_save,
            fail_on_commit=self.fail_on_commit,
        )
        self.units.append(unit)
        return unit

    def create(
        self,
        *,
        actor: TrustedTelegramIdentity = OWNER,
        location: LocationDraftInput | None = None,
    ) -> ListingDraft:
        return run(
            self.service.create_draft(
                actor=actor,
                required_versions=REQUIRED,
                title="Power drill",
                location=location,
            )
        )

    def assert_no_change(self, original: dict[ListingId, ListingDraft]) -> None:
        assert self.drafts == original
        assert self.units[-1].commits == 0


@pytest.fixture
def listing() -> DraftFixture:
    return DraftFixture()


def test_create_minimal_draft_uses_trusted_actor_and_commits(
    listing: DraftFixture,
) -> None:
    assert listing.owner.phone is None and listing.owner.email is None
    draft = listing.create()

    assert draft.listing_id == ListingId(UUID(int=1))
    assert draft.owner_user_id == listing.owner.user_id
    assert draft.title == "Power drill"
    assert draft.created_at == draft.updated_at == NOW
    assert draft.location is None
    assert draft.contact_preferences == ListingContactPreferences()
    assert draft.is_public is False
    assert not draft.is_ready_for_submission
    assert listing.drafts == {draft.listing_id: draft}
    assert listing.units[-1].commits == 1


@pytest.mark.parametrize("point", [None, POINT])
def test_create_complete_draft_without_contact_data_or_disclosure_consent(
    listing: DraftFixture, point: GeoPoint | None
) -> None:
    assert listing.owner.direct_contact_disclosure_history == ()
    direct = ListingContactPreferences(
        ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
    )
    location = LocationDraftInput(CITY.city_id, point)
    if point is not None:
        assert str(point.latitude) not in repr(location)
        assert str(point.longitude) not in repr(location)
    draft = run(
        listing.service.create_draft(
            actor=OWNER,
            required_versions=REQUIRED,
            claimed_telegram_user_id=123,
            title="  Drill set ",
            description="  Drill\r\nwith bits  ",
            rental_terms="Pickup",
            category=ListingCategory.TOOLS,
            price=PRICE,
            location=location,
            contact_preferences=direct,
            photos=["b", "a"],
        )
    )
    assert draft.title == "Drill set"
    assert draft.description == "Drill\nwith bits"
    assert draft.rental_terms == "Pickup"
    assert draft.category is ListingCategory.TOOLS
    assert draft.price is PRICE
    assert draft.contact_preferences is direct
    assert draft.photos == ("b", "a")
    assert draft.location == ListingLocation(CITY.city_id, point)
    assert draft.is_ready_for_submission
    assert draft.is_public is False
    assert listing.units[-1].commits == 1


def test_get_and_list_are_owner_scoped_read_only_operations(
    listing: DraftFixture,
) -> None:
    assert (
        run(listing.service.list_own_drafts(actor=OWNER, required_versions=REQUIRED))
        == ()
    )
    first = listing.create()
    other = listing.create(actor=OTHER)
    second = listing.create()
    assert (
        run(
            listing.service.get_own_draft(
                actor=OWNER, listing_id=first.listing_id, required_versions=REQUIRED
            )
        )
        == first
    )
    assert listing.units[-1].commits == 0
    assert set(
        run(listing.service.list_own_drafts(actor=OWNER, required_versions=REQUIRED))
    ) == {first, second}
    assert run(
        listing.service.list_own_drafts(actor=OTHER, required_versions=REQUIRED)
    ) == (other,)
    assert listing.units[-1].commits == 0


@pytest.mark.parametrize("edit", [False, True])
def test_nonowner_is_denied_even_with_administrative_permission(
    listing: DraftFixture, edit: bool
) -> None:
    authorized_admin = run(
        AuthorizationService(listing.identity_unit).authorize_administrative_action(
            actor=OTHER,
            permission=AdminPermission.MODERATE_LISTINGS,
            required_versions=REQUIRED,
        )
    )
    assert authorized_admin.user_id == listing.other.user_id
    draft = listing.create()
    operation = listing.service.edit_draft if edit else listing.service.get_own_draft
    with pytest.raises(ListingAccessDeniedError):
        run(
            operation(
                actor=OTHER, listing_id=draft.listing_id, required_versions=REQUIRED
            )
        )
    listing.assert_no_change({draft.listing_id: draft})


@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize(
    ("listing_id", "error"),
    [
        (MISSING_LISTING, ListingNotFoundError),
        (cast(ListingId, UUID(int=1)), ListingValidationError),
        (cast(ListingId, None), ListingValidationError),
    ],
)
def test_missing_and_invalid_listing_ids(
    listing: DraftFixture, edit: bool, listing_id: ListingId, error: type[Exception]
) -> None:
    operation = listing.service.edit_draft if edit else listing.service.get_own_draft
    with pytest.raises(error):
        run(operation(actor=OWNER, listing_id=listing_id, required_versions=REQUIRED))
    listing.assert_no_change({})


@pytest.mark.parametrize("operation", ["create", "get", "list", "edit"])
@pytest.mark.parametrize(
    ("actor", "versions", "claimed_id", "error"),
    [
        (
            TrustedTelegramIdentity(TelegramUserId(789)),
            REQUIRED,
            None,
            UnregisteredUserError,
        ),
        (OWNER, STALE, None, AuthorizationDeniedError),
        (OWNER, REQUIRED, 456, ActorMismatchError),
        (cast(TrustedTelegramIdentity, 123), REQUIRED, None, IdentityValidationError),
        (OWNER, cast(RequiredLegalVersions, object()), None, IdentityValidationError),
    ],
)
def test_all_use_cases_authorize_before_draft_access(
    listing: DraftFixture,
    operation: str,
    actor: TrustedTelegramIdentity,
    versions: RequiredLegalVersions,
    claimed_id: int | None,
    error: type[Exception],
) -> None:
    draft = listing.create()
    arguments = AuthorizationArguments(
        actor=actor, required_versions=versions, claimed_telegram_user_id=claimed_id
    )
    with pytest.raises(error):
        if operation == "create":
            run(listing.service.create_draft(title="New draft", **arguments))
        elif operation == "list":
            run(listing.service.list_own_drafts(**arguments))
        elif operation == "get":
            run(listing.service.get_own_draft(listing_id=draft.listing_id, **arguments))
        else:
            run(
                listing.service.edit_draft(
                    listing_id=draft.listing_id, title="Edited", **arguments
                )
            )
    listing.assert_no_change({draft.listing_id: draft})


def test_missing_required_legal_records_are_denied(listing: DraftFixture) -> None:
    listing.users[OWNER.telegram_user_id] = replace(
        listing.owner, privacy_notice_acknowledgment=None
    )
    with pytest.raises(AuthorizationDeniedError):
        listing.create()
    listing.assert_no_change({})


@pytest.mark.parametrize(
    ("city_id", "point"),
    [(cast(CityId, UUID(int=100)), None), (CITY.city_id, cast(GeoPoint, (0, 0)))],
)
def test_location_input_requires_valid_city_and_coordinates(
    city_id: CityId, point: GeoPoint | None
) -> None:
    with pytest.raises(ListingValidationError):
        LocationDraftInput(city_id, point)


@pytest.mark.parametrize(
    ("location", "error"),
    [
        (LocationDraftInput(CityId(UUID(int=999))), UnknownCityError),
        (LocationDraftInput(RETIRED.city_id), InactiveCityError),
        (LocationDraftInput(MERGED.city_id), InactiveCityError),
        (
            LocationDraftInput(CITY.city_id, GeoPoint(Decimal("0"), Decimal("0"))),
            LocationValidationError,
        ),
        (
            cast(LocationDraftInput, ListingLocation(CITY.city_id)),
            ListingValidationError,
        ),
    ],
)
def test_rejected_new_location_leaves_storage_unchanged_on_create_and_edit(
    listing: DraftFixture, location: LocationDraftInput, error: type[Exception]
) -> None:
    with pytest.raises(error):
        listing.create(location=location)
    listing.assert_no_change({})
    draft = listing.create(location=LocationDraftInput(OTHER_CITY.city_id))
    with pytest.raises(error):
        run(
            listing.service.edit_draft(
                actor=OWNER,
                required_versions=REQUIRED,
                listing_id=draft.listing_id,
                title="Changed",
                location=location,
            )
        )
    listing.assert_no_change({draft.listing_id: draft})


@pytest.mark.parametrize("point", [None, POINT])
def test_edit_changes_draft_content_and_can_clear_location(
    listing: DraftFixture, point: GeoPoint | None
) -> None:
    draft = listing.create()
    listing.now = LATER
    direct = ListingContactPreferences(
        ListingContactMode.IN_BOT_AND_DIRECT, share_email=True
    )
    edited = run(
        listing.service.edit_draft(
            actor=OWNER,
            required_versions=REQUIRED,
            claimed_telegram_user_id=123,
            listing_id=draft.listing_id,
            title="  Drill kit  ",
            description="Box with drill and bits",
            rental_terms=" Meet at station ",
            category=ListingCategory.TOOLS,
            price=PRICE,
            location=LocationDraftInput(CITY.city_id, point),
            contact_preferences=direct,
            photos=["second", "first"],
        )
    )
    assert edited == ListingDraft(
        draft.listing_id,
        draft.owner_user_id,
        "Drill kit",
        NOW,
        LATER,
        "Box with drill and bits",
        "Meet at station",
        ListingCategory.TOOLS,
        PRICE,
        ListingLocation(CITY.city_id, point),
        direct,
        ("second", "first"),
    )
    assert edited.is_ready_for_submission
    assert edited.is_public is False
    assert listing.drafts[draft.listing_id] is edited
    assert listing.units[-1].commits == 1
    cleared = run(
        listing.service.edit_draft(
            actor=OWNER,
            required_versions=REQUIRED,
            listing_id=draft.listing_id,
            location=None,
            description=None,
            rental_terms=None,
            category=None,
            price=None,
        )
    )
    assert cleared.missing_submission_fields() == (
        "description",
        "rental_terms",
        "category",
        "price",
        "location",
    )
    assert cleared.title == edited.title
    assert cleared.photos == edited.photos
    assert cleared.contact_preferences == direct
    assert listing.drafts[draft.listing_id] is cleared
    assert listing.units[-1].commits == 1


@pytest.mark.parametrize("status", [CityStatus.RETIRED, CityStatus.MERGED])
def test_edit_preserves_unmodified_location_after_catalog_status_change(
    listing: DraftFixture, status: CityStatus
) -> None:
    draft = listing.create(location=LocationDraftInput(CITY.city_id, POINT))
    successor = OTHER_CITY.city_id if status is CityStatus.MERGED else None
    listing.cities[CITY.city_id] = replace(
        CITY, status=status, merged_into_city_id=successor
    )
    edited = run(
        listing.service.edit_draft(
            actor=OWNER,
            required_versions=REQUIRED,
            listing_id=draft.listing_id,
            title="Replacement title",
            price=PRICE,
        )
    )
    assert edited.location is draft.location
    assert edited.title == "Replacement title"
    assert edited.price is PRICE
    assert listing.drafts[draft.listing_id] is edited
    assert listing.units[-1].commits == 1
    with pytest.raises(InactiveCityError):
        run(
            listing.service.edit_draft(
                actor=OWNER,
                required_versions=REQUIRED,
                listing_id=draft.listing_id,
                location=LocationDraftInput(CITY.city_id, POINT),
            )
        )
    listing.assert_no_change({draft.listing_id: edited})


def test_create_rejects_edit_sentinel_for_location(listing: DraftFixture) -> None:
    with pytest.raises(ListingValidationError):
        listing.create(location=cast(LocationDraftInput, LISTING_UNSET))
    listing.assert_no_change({})


@pytest.mark.parametrize("photos", ["file", iter(("file",)), None, LISTING_UNSET])
def test_create_validates_photo_collection_before_converting_to_tuple(
    listing: DraftFixture, photos: object
) -> None:
    with pytest.raises(ListingValidationError):
        run(
            listing.service.create_draft(
                actor=OWNER,
                required_versions=REQUIRED,
                title="Power drill",
                photos=cast(Collection[str], photos),
            )
        )
    listing.assert_no_change({})


def test_invalid_create_and_edit_do_not_commit(listing: DraftFixture) -> None:
    with pytest.raises(ListingValidationError):
        run(
            listing.service.create_draft(
                actor=OWNER, required_versions=REQUIRED, title="x"
            )
        )
    listing.assert_no_change({})
    draft = listing.create()
    with pytest.raises(ListingValidationError):
        run(
            listing.service.edit_draft(
                actor=OWNER,
                required_versions=REQUIRED,
                listing_id=draft.listing_id,
                title="Changed",
                price=cast(RentalPrice, "0.00"),
            )
        )
    listing.assert_no_change({draft.listing_id: draft})


def test_concurrent_save_conflict_preserves_the_committed_winner(
    listing: DraftFixture,
) -> None:
    draft = listing.create()
    winner = draft.with_updates(updated_at=LATER, title="Concurrent title")

    async def concurrent_commit() -> None:
        listing.before_save = None
        async with listing.new_unit() as competitor:
            assert await competitor.drafts.get_by_id(draft.listing_id) is draft
            await competitor.drafts.save(winner)
            await competitor.commit()

    listing.before_save = concurrent_commit
    with pytest.raises(ConcurrentListingUpdateError):
        run(
            listing.service.edit_draft(
                actor=OWNER,
                required_versions=REQUIRED,
                listing_id=draft.listing_id,
                title="Losing change",
            )
        )
    assert listing.drafts == {draft.listing_id: winner}
    assert [unit.commits for unit in listing.units] == [1, 0, 1]


def test_commit_failure_discards_staged_edit(listing: DraftFixture) -> None:
    draft = listing.create()
    listing.fail_on_commit = True
    with pytest.raises(RuntimeError, match="Injected draft commit failure"):
        run(
            listing.service.edit_draft(
                actor=OWNER,
                required_versions=REQUIRED,
                listing_id=draft.listing_id,
                title="Changed",
            )
        )
    listing.assert_no_change({draft.listing_id: draft})
