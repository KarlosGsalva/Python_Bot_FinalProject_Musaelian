from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.domain.criteria import PriceFilter, SearchCriteria
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    GeoPoint,
    ListingLocation,
)
from marketplace.discovery.domain.matching import SearchCandidate
from marketplace.discovery.domain.radius_matching import (
    DistanceCalculationError,
    RadiusFilter,
)
from marketplace.discovery.domain.results import (
    InvalidSearchResultError,
    SearchRequest,
    SearchRow,
    SearchSort,
)
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingId,
    ListingValidationError,
)

CITY = CityCatalogEntry(CityId(UUID(int=2)), "RU", "Москва", "Москва")
POINT = GeoPoint(Decimal(0), Decimal(0))
NOW = datetime(2026, 1, 1, tzinfo=UTC)
CRITERIA = SearchCriteria(
    price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY),
    radius=RadiusFilter(POINT, 5),
)


def row(
    i: int, amount: str = "0", seconds: int = 0, distance: float | None = None
) -> SearchRow:
    candidate = SearchCandidate(
        ListingAvailabilityState(
            ListingId(UUID(int=i)), ListingStatus.APPROVED, 1, 1, True
        ),
        "Camera",
        "Blue digital camera",
        RentalPrice(Decimal(amount), Currency.RUB, RentalPeriodUnit.DAY),
        ListingLocation(CITY.city_id, POINT),
    )
    return SearchRow(
        candidate,
        ListingCategory.PHOTO_VIDEO,
        NOW + timedelta(seconds=seconds),
        CITY,
        False,
        0,
        distance,
    )


@pytest.mark.parametrize("size", [999, 1000, 1001, 1021])
@pytest.mark.parametrize("limit", [1, 3, 5, 20])
def test_walk_every_accessible_position(size: int, limit: int) -> None:
    ordered = [row(i) for i in range(size, 0, -1)]
    offset = 0
    visited: list[int] = []
    while True:
        request = SearchRequest(SearchCriteria(), limit=limit, offset=offset)
        assert request.fetch_limit == min(limit, 1000 - offset) + 1
        fetched = tuple(ordered[offset : offset + request.fetch_limit])
        page = request.page(fetched)
        visited.extend(item.listing_id.value.int for item in page.items)
        if not page.has_more:
            assert page.next_offset is None
            assert page.navigation_limit_reached is (size > 1000)
            break
        assert not page.navigation_limit_reached
        assert len(page.items) == limit
        assert page.next_offset is not None
        assert page.next_offset == offset + limit < 1000
        offset = page.next_offset
    assert visited == list(range(size, max(0, size - 1000), -1))


@pytest.mark.parametrize(
    "sort,expected",
    [
        (SearchSort.NEWEST, [5, 1, 2, 4, 3]),
        (SearchSort.PRICE_ASC, [5, 2, 4, 3, 1]),
        (SearchSort.PRICE_DESC, [1, 2, 4, 3, 5]),
        (SearchSort.DISTANCE_ASC, [4, 3, 1, 2, 5]),
    ],
)
def test_order_before_slicing_and_filter_before_ranking(
    sort: SearchSort, expected: list[int]
) -> None:
    rows = [
        row(1, "9999999999999999.99", 1, 3000),
        row(2, "9999999999999999.98", 0, 1001),
        row(3, "9999999999999999.98", -1, 0),
        row(4, "9999999999999999.98", -1, 1000),
        row(5, "0", 2, 5000),
        row(6, "0", 2, 5001),
    ]
    other = row(7, "0", 3, 0)
    rows.append(
        replace(
            other,
            candidate=replace(
                other.candidate,
                price=replace(other.candidate.price, currency=Currency.USD),
            ),
        )
    )
    visited = []
    for offset in (0, 2, 4):
        request = SearchRequest(CRITERIA, sort, 2, offset)
        fetched = request.fetch_matches(rows)
        assert len(fetched) <= 3
        page = request.page(fetched)
        visited.extend(item.listing_id.value.int for item in page.items)
        rows.reverse()
    assert visited == expected


def test_arbitrary_offset_and_partial_window() -> None:
    rows = [row(i) for i in range(1, 1022)]
    request = SearchRequest(SearchCriteria(), limit=20, offset=999)
    page = request.page(request.fetch_matches(rows))
    assert [item.listing_id.value.int for item in page.items] == [22]
    assert page.navigation_limit_reached and page.next_offset is None
    request = replace(request, offset=7)
    assert (
        request.page(request.fetch_matches(rows)).items[0].listing_id.value.int == 1014
    )


@pytest.mark.parametrize(
    "bad",
    [
        (row(1), row(1)),
        (row(1), row(2)),
        (row(3), row(2), row(1)),
        (row(2), row(1, distance=1)),
    ],
)
def test_inconsistent_lookahead_is_rejected(bad: tuple[SearchRow, ...]) -> None:
    with pytest.raises(InvalidSearchResultError):
        SearchRequest(SearchCriteria(), limit=1).page(bad)


def test_invalid_summary_source() -> None:
    with pytest.raises(ListingValidationError):
        replace(row(1), created_at=NOW.replace(tzinfo=None))
    for count in (True, -1, 11):
        with pytest.raises(InvalidSearchResultError):
            replace(row(1), photo_count=count)
    with pytest.raises(InvalidSearchResultError):
        replace(row(1), city=replace(CITY, city_id=CityId(UUID(int=77))))


def test_malformed_query_row_is_rejected_before_projection() -> None:
    with pytest.raises(InvalidSearchResultError):
        SearchRequest(SearchCriteria()).page((cast(SearchRow, object()),))


def test_measurement_required_only_for_radius_candidates_with_a_position() -> None:
    for measurement in (None, float("nan"), -1.0, True):
        with pytest.raises(DistanceCalculationError):
            SearchRequest(CRITERIA).page((row(1, distance=measurement),))


def test_metadata_validation() -> None:
    with pytest.raises(InvalidSearchResultError):
        replace(row(1), category=cast(ListingCategory, "OTHER"))
    with pytest.raises(InvalidSearchResultError):
        replace(row(1), duplicate_city_name=cast(bool, 1))
