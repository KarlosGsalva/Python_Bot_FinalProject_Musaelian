from asyncio import run
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.application.search import PublicSearch
from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
    SearchCriteriaValidationError,
)
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
    InactiveCityError,
    ListingLocation,
)
from marketplace.discovery.domain.matching import SearchCandidate, matches_listing
from marketplace.discovery.domain.radius_matching import RadiusFilter
from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    UnregisteredUserError,
)
from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimiterUnavailableError,
    RateLimitExceededError,
)
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    ActorMismatchError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import ListingId

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACTOR = TrustedTelegramIdentity(TelegramUserId(123))
USER = RegisteredUser(
    user_id=UserId(UUID(int=1)),
    telegram_identity=ACTOR,
    display_name="Alex",
    terms_acceptance=TermsOfServiceAcceptance("1", NOW),
    privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("1", NOW),
)
CITY = CityCatalogEntry(CityId(UUID(int=2)), "RU", "Москва", "Москва")
POINT = GeoPoint(Decimal("55.75"), Decimal("37.6"))
STATE = ListingAvailabilityState(
    ListingId(UUID(int=3)), ListingStatus.APPROVED, 2, 2, True
)
ROW = SearchCandidate(
    STATE,
    "Camera",
    "Blue digital camera",
    RentalPrice(Decimal(5), Currency.RUB, RentalPeriodUnit.DAY),
    ListingLocation(CITY.city_id, POINT),
)
ALL = SearchCriteria(
    keyword=KeywordFilter("blue camera"),
    price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, max_amount=Decimal(5)),
    radius=RadiusFilter(POINT, 1),
    city_id=CITY.city_id,
)
STORE = run_path(str(Path(__file__).parents[1] / "identity" / "fake_rate_limits.py"))[
    "InMemoryRateLimitStore"
]


@pytest.mark.parametrize(
    "row",
    [
        replace(ROW, description="Red digital camera"),
        replace(ROW, price=replace(ROW.price, amount=Decimal(6))),
        replace(ROW, location=ListingLocation(CityId(UUID(int=4)), POINT)),
        replace(ROW, location=ListingLocation(CITY.city_id)),
        replace(
            ROW,
            location=ListingLocation(CITY.city_id, GeoPoint(Decimal(0), Decimal(0))),
        ),
    ],
)
def test_shared_matching_requires_every_filter(row: SearchCandidate) -> None:
    assert matches_listing(ALL, ROW)
    assert not matches_listing(ALL, row)
    assert matches_listing(SearchCriteria(), row)


class Reads:
    def __init__(self) -> None:
        self.user: RegisteredUser | None = USER
        self.allowed = True
        self.city = CITY
        self.rows: tuple[SearchCandidate, ...] = (ROW,)
        self.calls: list[str] = []

    async def get_by_telegram_user_id(
        self, actor_id: TelegramUserId
    ) -> RegisteredUser | None:
        assert actor_id == ACTOR.telegram_user_id
        self.calls.append("identity")
        return self.user

    async def may_search(self, user_id: UserId) -> bool:
        assert user_id == USER.user_id
        self.calls.append("access")
        return self.allowed

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry:
        assert city_id == CITY.city_id
        self.calls.append("city")
        return self.city

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        raise AssertionError

    async def candidates(self, criteria: SearchCriteria) -> tuple[SearchCandidate, ...]:
        self.calls.append("query")
        return self.rows


class Scenario:
    def __init__(self) -> None:
        self.now = NOW
        self.store = STORE(lambda: self.now)
        self.reads = Reads()
        self.search = PublicSearch(
            identities=self.reads,
            access=self.reads,
            listings=self.reads,
            catalog=CityCatalogService(self.reads),
            limits=PreventiveRateLimitService(self.store),
            required_versions=RequiredLegalVersions("1", "1"),
        )

    def execute(self, criteria: SearchCriteria = ALL) -> tuple[ListingId, ...]:
        return run(self.search.execute(actor=ACTOR, criteria=criteria))


def test_only_current_public_matches_leave_query() -> None:
    case = Scenario()
    assert case.execute() == (STATE.listing_id,)
    assert case.reads.calls == ["identity", "access", "city", "query"]
    for state in (
        replace(STATE, is_active=False),
        replace(STATE, is_restricted=True),
        replace(STATE, approved_content_version=1),
        replace(STATE, status=ListingStatus.REJECTED),
    ):
        case.reads.rows = (replace(ROW, availability=state),)
        assert case.execute(SearchCriteria()) == ()
        assert not matches_listing(ALL, case.reads.rows[0])
    case.reads.rows = (replace(ROW, description="Red camera"),)
    assert case.execute() == ()
    case.reads.rows = ()
    assert case.execute() == ()


@pytest.mark.parametrize(
    "user",
    [
        None,
        replace(USER, terms_acceptance=None),
        replace(USER, privacy_notice_acknowledgment=None),
        replace(USER, terms_acceptance=TermsOfServiceAcceptance("0", NOW)),
        replace(
            USER, privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("0", NOW)
        ),
    ],
)
def test_requires_current_registration(user: RegisteredUser | None) -> None:
    case = Scenario()
    case.reads.user = user
    with pytest.raises(
        UnregisteredUserError if user is None else AuthorizationDeniedError
    ):
        case.execute()
    assert case.reads.calls == ["identity"]


def test_access_is_rechecked_before_city_and_query() -> None:
    case = Scenario()
    with pytest.raises(ActorMismatchError):
        run(
            case.search.execute(actor=ACTOR, criteria=ALL, claimed_telegram_user_id=999)
        )
    assert not case.store.calls and not case.reads.calls
    assert case.execute()
    case.reads.calls.clear()
    case.reads.allowed = False
    with pytest.raises(AuthorizationDeniedError):
        case.execute()
    assert case.reads.calls == ["identity", "access"]


def test_retired_city_is_not_dropped() -> None:
    case = Scenario()
    case.reads.city = replace(CITY, status=CityStatus.RETIRED)
    with pytest.raises(InactiveCityError):
        case.execute()
    assert "query" not in case.reads.calls


def test_disjoint_windows_before_any_reads() -> None:
    case = Scenario()
    for criteria, limit in [(ALL, 5), (SearchCriteria(), 30)]:
        for _ in range(limit):
            assert case.execute(criteria)
        case.reads.calls.clear()
        with pytest.raises(RateLimitExceededError) as error:
            case.execute(criteria)
        assert error.value.retry_after_seconds == 60
        assert not case.reads.calls
    assert len(case.store.calls) == 37
    case.now += timedelta(seconds=60)
    assert case.execute() and case.execute(SearchCriteria())


@pytest.mark.parametrize("criteria", [ALL, SearchCriteria()])
def test_outage_denies_before_any_reads(criteria: SearchCriteria) -> None:
    case = Scenario()
    case.store.unavailable = True
    with pytest.raises(RateLimiterUnavailableError):
        case.execute(criteria)
    assert not case.reads.calls


def test_invalid_filters_cannot_turn_into_unfiltered_browsing() -> None:
    case = Scenario()
    with pytest.raises(SearchCriteriaValidationError):
        SearchCriteria(city_id=cast(CityId, "unknown"))
    with pytest.raises(SearchCriteriaValidationError):
        case.execute(cast(SearchCriteria, None))
    assert not case.reads.calls and not case.store.calls
    assert not SearchCriteria(city_id=CITY.city_id).is_unfiltered
    assert not matches_listing(ALL, None)


def test_city_only_and_radius_only_with_mixed_candidates() -> None:
    case = Scenario()
    city_only = replace(ROW, location=ListingLocation(CITY.city_id))
    nearby_id = ListingId(UUID(int=5))
    nearby = replace(
        ROW,
        availability=replace(STATE, listing_id=nearby_id),
        location=ListingLocation(CityId(UUID(int=6)), POINT),
    )
    case.reads.rows = (city_only, nearby)
    assert case.execute(SearchCriteria(city_id=CITY.city_id)) == (STATE.listing_id,)
    assert case.execute(SearchCriteria(radius=ALL.radius)) == (nearby_id,)
    assert case.execute() == ()
    assert set(case.execute(SearchCriteria())) == {STATE.listing_id, nearby_id}
    assert "55.75" not in repr(ALL)
    assert "55.75" not in repr(nearby)


def test_malformed_snapshots_and_criteria_fail_validation() -> None:
    with pytest.raises(SearchCriteriaValidationError):
        replace(ROW, availability=cast(ListingAvailabilityState, None))
    with pytest.raises(SearchCriteriaValidationError):
        replace(ROW, price=cast(RentalPrice, None))
    with pytest.raises(SearchCriteriaValidationError):
        replace(ROW, location=cast(ListingLocation, None))
    with pytest.raises(SearchCriteriaValidationError):
        matches_listing(cast(SearchCriteria, None), ROW)
    with pytest.raises(SearchCriteriaValidationError):
        matches_listing(ALL, cast(SearchCandidate, object()))
