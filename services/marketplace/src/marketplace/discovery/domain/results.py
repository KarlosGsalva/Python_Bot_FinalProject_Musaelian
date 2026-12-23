"""Public discovery projection, deterministic ranking and bounded navigation."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from marketplace.discovery.domain.city_matching import CityFilter
from marketplace.discovery.domain.criteria import (
    SearchCriteria,
    SearchCriteriaValidationError,
)
from marketplace.discovery.domain.location import CityCatalogEntry, GeoPoint
from marketplace.discovery.domain.matching import SearchCandidate, evaluate_listing
from marketplace.listings.domain.money import RentalPrice
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingId,
    require_listing_utc,
)

MAX_WINDOW = 1000


class InvalidSearchResultError(RuntimeError):
    """The query did not supply a consistent window of current matches."""


class SearchSort(Enum):
    NEWEST = "NEWEST"
    PRICE_ASC = "PRICE_ASC"
    PRICE_DESC = "PRICE_DESC"
    DISTANCE_ASC = "DISTANCE_ASC"


@dataclass(frozen=True, slots=True, repr=False)
class SearchItem:
    listing_id: ListingId
    title: str
    category: ListingCategory
    price: RentalPrice
    city_label: str
    photo_count: int
    created_at: datetime
    distance_bucket_km: int | None


@dataclass(frozen=True, slots=True, repr=False)
class SearchPage:
    items: tuple[SearchItem, ...]
    next_offset: int | None
    navigation_limit_reached: bool

    @property
    def has_more(self) -> bool:
        return self.next_offset is not None


@dataclass(frozen=True, slots=True, repr=False)
class SearchRow:
    """Internal snapshot with catalog metadata and the query's private measurement."""

    candidate: SearchCandidate
    category: ListingCategory
    created_at: datetime
    city: CityCatalogEntry
    duplicate_city_name: bool
    photo_count: int
    distance_m: float | None = None

    def __post_init__(self) -> None:
        require_listing_utc(self.created_at)
        if not isinstance(self.candidate, SearchCandidate) or not isinstance(
            self.category, ListingCategory
        ):
            raise InvalidSearchResultError("Invalid listing data")
        if (
            not isinstance(self.city, CityCatalogEntry)
            or self.city.city_id != self.candidate.location.city_id
        ):
            raise InvalidSearchResultError("Invalid catalog reference")
        if type(self.duplicate_city_name) is not bool:
            raise InvalidSearchResultError("Invalid city disambiguation")
        if type(self.photo_count) is not int or not 0 <= self.photo_count <= 10:
            raise InvalidSearchResultError("Invalid photo count")

    def _measurement(self, center: GeoPoint, coordinates: GeoPoint) -> float:
        if self.distance_m is None:
            raise InvalidSearchResultError("Missing search measurement")
        return self.distance_m

    def summary(self, criteria: SearchCriteria) -> SearchItem | None:
        if criteria.city_id == self.city.city_id:
            CityFilter.from_active_city(self.city)
        if criteria.radius is None and self.distance_m is not None:
            raise InvalidSearchResultError("Unexpected search measurement")
        match = evaluate_listing(criteria, self.candidate, calculate=self._measurement)
        if match is None:
            return None
        return SearchItem(
            listing_id=self.candidate.availability.listing_id,
            title=self.candidate.title,
            category=self.category,
            price=self.candidate.price,
            city_label=self.city.disambiguated_label(
                duplicate_name=self.duplicate_city_name
            ),
            photo_count=self.photo_count,
            created_at=self.created_at,
            distance_bucket_km=match.distance_bucket_km,
        )


@dataclass(frozen=True, slots=True, repr=False)
class SearchRequest:
    criteria: SearchCriteria
    sort: SearchSort = SearchSort.NEWEST
    limit: int = 5
    offset: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.criteria, SearchCriteria):
            raise SearchCriteriaValidationError(
                "Validated search criteria are required"
            )
        if not isinstance(self.sort, SearchSort):
            raise SearchCriteriaValidationError("Invalid search order")
        if (
            self.sort in (SearchSort.PRICE_ASC, SearchSort.PRICE_DESC)
            and self.criteria.price is None
        ):
            raise SearchCriteriaValidationError(
                "Price order requires a currency and period"
            )
        if self.sort is SearchSort.DISTANCE_ASC and self.criteria.radius is None:
            raise SearchCriteriaValidationError("Distance order requires a radius")
        if type(self.limit) is not int or not 1 <= self.limit <= 20:
            raise SearchCriteriaValidationError("Limit must be an integer from 1 to 20")
        if type(self.offset) is not int or not 0 <= self.offset < MAX_WINDOW:
            raise SearchCriteriaValidationError(
                "Offset must be an integer from 0 to 999"
            )

    @property
    def fetch_limit(self) -> int:
        """Request one extra match even at the cap to distinguish exhaustion."""
        return min(self.limit, MAX_WINDOW - self.offset) + 1

    def _rank(self, rows: Iterable[SearchRow]) -> list[tuple[SearchRow, SearchItem]]:
        matches = [
            (row, item)
            for row in rows
            if (item := row.summary(self.criteria)) is not None
        ]
        # Stable primary sort preserves both descending tie-breakers without
        # converting timestamps or applying arithmetic to exact Decimal prices.
        matches.sort(
            key=lambda pair: (pair[1].created_at, pair[1].listing_id.value),
            reverse=True,
        )
        if self.sort in (SearchSort.PRICE_ASC, SearchSort.PRICE_DESC):
            matches.sort(
                key=lambda pair: pair[1].price.amount,
                reverse=self.sort is SearchSort.PRICE_DESC,
            )
        elif self.sort is SearchSort.DISTANCE_ASC:
            matches.sort(key=lambda pair: pair[1].distance_bucket_km)
        return matches

    def fetch_matches(self, rows: Iterable[SearchRow]) -> tuple[SearchRow, ...]:
        """Reference query for in-memory reads, including one lookahead row."""
        ranked = self._rank(rows)
        return tuple(
            row for row, _ in ranked[self.offset : self.offset + self.fetch_limit]
        )

    def page(self, fetched: tuple[SearchRow, ...]) -> SearchPage:
        """Recheck the entire bounded result before exposing any item or signal."""
        if len(fetched) > self.fetch_limit:
            raise InvalidSearchResultError("Too many search rows")
        if any(not isinstance(row, SearchRow) for row in fetched):
            raise InvalidSearchResultError("Invalid search row")
        ranked = self._rank(fetched)
        if tuple(row for row, _ in ranked) != fetched:
            raise InvalidSearchResultError("Unexpected search membership or order")
        if len({item.listing_id for _, item in ranked}) != len(fetched):
            raise InvalidSearchResultError("Repeated listing")
        more = len(fetched) == self.fetch_limit
        end = self.offset + self.fetch_limit - 1
        return SearchPage(
            items=tuple(item for _, item in ranked[: self.fetch_limit - 1]),
            next_offset=end if more and end < MAX_WINDOW else None,
            navigation_limit_reached=more and end == MAX_WINDOW,
        )
