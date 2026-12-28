from asyncio import run
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.application import search as search_mod
from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.application.search import (
    PublicSearch,
    SearchUnavailableError,
)
from marketplace.discovery.domain.city_matching import CityFilter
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
    UnknownCityError,
)
from marketplace.discovery.domain.matching import SearchCandidate, matches_listing
from marketplace.discovery.domain.radius_matching import RadiusFilter
from marketplace.discovery.domain.results import SearchRequest, SearchRow, SearchSort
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
from marketplace.listings.domain.values import ListingCategory, ListingId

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

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]:
        self.calls.append("query")
        if request.criteria.city_id is not None:
            CityFilter.from_active_city(self.city)
        rows = []
        for candidate in self.rows:
            radius = request.criteria.radius
            point = candidate.location.coordinates
            distance = (
                radius.search_center.distance_m_to(point) if radius and point else None
            )
            rows.append(
                SearchRow(
                    candidate,
                    ListingCategory.PHOTO_VIDEO,
                    NOW,
                    replace(self.city, city_id=candidate.location.city_id),
                    True,
                    2,
                    distance,
                )
            )
        return request.fetch_matches(rows)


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

    def execute(
        self, criteria: SearchCriteria = ALL, *, offset: int = 0
    ) -> tuple[ListingId, ...]:
        page = run(self.search.execute(actor=ACTOR, criteria=criteria, offset=offset))
        return tuple(item.listing_id for item in page.items)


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


def test_default_page_and_later_empty_page() -> None:
    case = Scenario()
    case.reads.rows = tuple(
        replace(ROW, availability=replace(STATE, listing_id=ListingId(UUID(int=i))))
        for i in range(1, 7)
    )
    first = run(case.search.execute(actor=ACTOR, criteria=ALL))
    assert [item.listing_id.value.int for item in first.items] == [6, 5, 4, 3, 2]
    assert first.has_more and first.next_offset == 5
    assert not first.navigation_limit_reached
    last = run(case.search.execute(actor=ACTOR, criteria=ALL, offset=5))
    assert [item.listing_id.value.int for item in last.items] == [1]
    assert not last.has_more and last.next_offset is None
    case.reads.rows = ()
    empty = run(case.search.execute(actor=ACTOR, criteria=ALL, offset=5))
    assert empty.items == () and empty.next_offset is None
    assert not empty.has_more and not empty.navigation_limit_reached


@pytest.mark.parametrize(
    "limit,offset",
    [(True, 0), (0, 0), (21, 0), (1, False), (1, -1), (1, 1000), (1.0, 0), (1, "0")],
)
def test_bad_navigation_precedes_quota_and_reads(limit: object, offset: object) -> None:
    case = Scenario()
    with pytest.raises(SearchCriteriaValidationError):
        run(
            case.search.execute(
                actor=ACTOR,
                criteria=ALL,
                limit=cast(int, limit),
                offset=cast(int, offset),
            )
        )
    assert not case.reads.calls and not case.store.calls


@pytest.mark.parametrize(
    "sort",
    [
        SearchSort.PRICE_ASC,
        SearchSort.PRICE_DESC,
        SearchSort.DISTANCE_ASC,
        "NEWEST",
        None,
    ],
)
def test_sort_prerequisites_before_protected_work(sort: object) -> None:
    case = Scenario()
    with pytest.raises(SearchCriteriaValidationError):
        run(
            case.search.execute(
                actor=ACTOR, criteria=SearchCriteria(), sort=cast(SearchSort, sort)
            )
        )
    assert not case.reads.calls and not case.store.calls


def test_public_summary_allowlist() -> None:
    case = Scenario()
    page = run(
        case.search.execute(actor=ACTOR, criteria=ALL, sort=SearchSort.DISTANCE_ASC)
    )
    (item,) = page.items
    assert {field.name: getattr(item, field.name) for field in fields(item)} == {
        "listing_id": STATE.listing_id,
        "title": ROW.title,
        "category": ListingCategory.PHOTO_VIDEO,
        "price": ROW.price,
        "city_label": "Москва, Москва",
        "photo_count": 2,
        "created_at": NOW,
        "distance_bucket_km": 1,
    }
    assert {field.name for field in fields(page)} == {
        "items",
        "next_offset",
        "navigation_limit_reached",
    }
    plain = run(case.search.execute(actor=ACTOR, criteria=SearchCriteria()))
    assert plain.items == (replace(item, distance_bucket_km=None),)


def test_later_page_revalidates_current_state_and_permission() -> None:
    case = Scenario()
    other = replace(ROW, availability=replace(STATE, listing_id=ListingId(UUID(int=4))))
    case.reads.rows = (ROW, other)
    first = run(case.search.execute(actor=ACTOR, criteria=ALL, limit=1))
    assert first.next_offset == 1
    assert case.execute(offset=1) == (STATE.listing_id,)
    case.reads.rows = (
        replace(ROW, availability=replace(STATE, is_restricted=True)),
        other,
    )
    assert case.execute(offset=1) == ()
    case.reads.calls.clear()
    case.reads.allowed = False
    with pytest.raises(AuthorizationDeniedError):
        case.execute(offset=1)
    assert case.reads.calls == ["identity", "access"]
    case.reads.calls.clear()
    case.reads.user = replace(USER, terms_acceptance=None)
    with pytest.raises(AuthorizationDeniedError):
        case.execute(offset=1)
    assert case.reads.calls == ["identity"]


@pytest.mark.parametrize("criteria,limit", [(ALL, 5), (SearchCriteria(), 30)])
def test_page_requests_share_quota_with_first_page(
    criteria: SearchCriteria, limit: int
) -> None:
    case = Scenario()
    assert case.execute(criteria)
    for offset in range(1, limit):
        assert case.execute(criteria, offset=offset) == ()
    case.reads.calls.clear()
    with pytest.raises(RateLimitExceededError) as error:
        case.execute(criteria, offset=limit)
    assert error.value.retry_after_seconds == 60
    assert not case.reads.calls
    case.now += timedelta(seconds=60)
    assert case.execute(criteria, offset=limit) == ()
    case.reads.calls.clear()
    case.store.unavailable = True
    with pytest.raises(RateLimiterUnavailableError):
        case.execute(criteria, offset=limit)
    assert not case.reads.calls


@pytest.mark.parametrize("failure", ["outage", "stale"])
def test_query_failure_is_sanitized_and_distinct_from_empty(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = Scenario()

    async def broken(request: SearchRequest) -> tuple[SearchRow, ...]:
        if failure == "outage":
            raise TimeoutError("private query 55.75")
        visible = SearchRow(ROW, ListingCategory.PHOTO_VIDEO, NOW, CITY, False, 0, 0.0)
        hidden = replace(
            ROW,
            availability=replace(
                STATE, is_active=False, listing_id=ListingId(UUID(int=2))
            ),
        )
        return visible, replace(visible, candidate=hidden)

    monkeypatch.setattr(case.reads, "fetch", broken)
    with pytest.raises(SearchUnavailableError, match="Search unavailable") as exc:
        run(case.search.execute(actor=ACTOR, criteria=ALL, limit=1))
    assert "55.75" not in str(exc.value)
    assert exc.value.__suppress_context__


@pytest.mark.parametrize(
    "operation", ["get_by_telegram_user_id", "may_search", "get_by_id"]
)
def test_failed_prerequisite_reads_abort_search(
    operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = Scenario()

    async def unavailable(*args: object) -> None:
        raise TimeoutError("sensitive diagnostic")

    monkeypatch.setattr(case.reads, operation, unavailable)
    with pytest.raises(SearchUnavailableError, match="Search unavailable"):
        case.execute(offset=1)
    assert "query" not in case.reads.calls


@pytest.mark.parametrize("status", [CityStatus.RETIRED, CityStatus.MERGED])
@pytest.mark.parametrize("position", ["item", "lookahead", "empty"])
def test_selected_city_changes_during_query(
    status: CityStatus, position: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = Scenario()
    city = replace(
        CITY,
        status=status,
        merged_into_city_id=CityId(UUID(int=7))
        if status is CityStatus.MERGED
        else None,
    )

    async def changed(request: SearchRequest) -> tuple[SearchRow, ...]:
        if position == "empty":
            raise InactiveCityError("City is unavailable for selection")
        stale = SearchRow(ROW, ListingCategory.PHOTO_VIDEO, NOW, city, False, 0)
        if position == "item":
            return (stale,)
        first = replace(
            ROW, availability=replace(STATE, listing_id=ListingId(UUID(int=4)))
        )
        return replace(stale, candidate=first, city=CITY), stale

    monkeypatch.setattr(case.reads, "fetch", changed)
    with pytest.raises(InactiveCityError):
        run(
            case.search.execute(
                actor=ACTOR, criteria=SearchCriteria(city_id=CITY.city_id), limit=1
            )
        )
    if position == "item":
        assert case.execute(SearchCriteria()) == (STATE.listing_id,)


def test_missing_city_in_query_is_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    case = Scenario()

    async def missing(request: SearchRequest) -> tuple[SearchRow, ...]:
        raise UnknownCityError("internal city identifier")

    monkeypatch.setattr(case.reads, "fetch", missing)
    with pytest.raises(UnknownCityError, match="City is missing from the catalog"):
        case.execute()


@pytest.mark.parametrize(
    "user",
    [
        replace(USER, terms_acceptance=None),
        replace(USER, privacy_notice_acknowledgment=None),
        replace(USER, terms_acceptance=TermsOfServiceAcceptance("0", NOW)),
        replace(
            USER, privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("0", NOW)
        ),
    ],
)
@pytest.mark.parametrize("offset", [0, 5])
def test_legal_records_failure_raises_distinct_typed_error(
    user: RegisteredUser, offset: int
) -> None:
    legal_err = getattr(search_mod, "SearchLegalRecordsRequiredError", None)
    assert isinstance(legal_err, type)
    assert issubclass(legal_err, AuthorizationDeniedError)
    case = Scenario()
    case.reads.user = user
    with pytest.raises(legal_err) as caught:
        case.execute(offset=offset)
    assert type(caught.value) is legal_err
    assert case.reads.calls == ["identity"]
    assert len(case.store.calls) == 1


@pytest.mark.parametrize("allowed", [False, None, 1])
@pytest.mark.parametrize("offset", [0, 5])
def test_denied_search_permission_is_distinct_from_legal_records_error(
    allowed: object, offset: int
) -> None:
    legal_err = getattr(search_mod, "SearchLegalRecordsRequiredError", None)
    assert isinstance(legal_err, type)
    assert issubclass(legal_err, AuthorizationDeniedError)
    case = Scenario()
    case.reads.allowed = cast(bool, allowed)
    with pytest.raises(AuthorizationDeniedError) as caught:
        case.execute(offset=offset)
    assert type(caught.value) is AuthorizationDeniedError
    assert not isinstance(caught.value, legal_err)
    assert case.reads.calls == ["identity", "access"]
    assert len(case.store.calls) == 1


def test_corrupted_identity_mismatch_is_sanitized_not_legal_error() -> None:
    case = Scenario()
    case.reads.user = replace(
        USER, telegram_identity=TrustedTelegramIdentity(TelegramUserId(456))
    )
    with pytest.raises(SearchUnavailableError, match="Search unavailable") as caught:
        case.execute()
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert case.reads.calls == ["identity"]
    assert len(case.store.calls) == 1


def test_query_failure_strips_private_exception_cause_and_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = Scenario()

    async def boom(request: SearchRequest) -> tuple[SearchRow, ...]:
        raise RuntimeError("sql leak 55.75183 37.61572 secret-kw-r10")

    monkeypatch.setattr(case.reads, "fetch", boom)
    with pytest.raises(SearchUnavailableError, match="Search unavailable") as caught:
        case.execute()
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    for secret in ("55.75183", "37.61572", "secret-kw-r10"):
        assert secret not in str(caught.value)
        assert secret not in repr(caught.value)


@pytest.mark.parametrize(
    ("exc_cls", "secret"),
    [
        (UnknownCityError, "internal-city-secret-991"),
        (InactiveCityError, "internal-inactive-secret-992"),
    ],
)
def test_city_errors_strip_private_exception_cause_and_context(
    exc_cls: type[UnknownCityError] | type[InactiveCityError],
    secret: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = Scenario()

    async def fail_city(request: SearchRequest) -> tuple[SearchRow, ...]:
        raise exc_cls(secret)

    monkeypatch.setattr(case.reads, "fetch", fail_city)
    with pytest.raises(exc_cls) as caught:
        case.execute()
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert secret not in str(caught.value)
    assert secret not in repr(caught.value)
