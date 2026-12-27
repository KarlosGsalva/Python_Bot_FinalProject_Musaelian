"""PostgreSQL/PostGIS combined SQL query adapter for Marketplace Discovery."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import NoReturn
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.discovery.domain.criteria import (
    SearchCriteria,
    SearchCriteriaValidationError,
)
from marketplace.discovery.domain.location import (
    CityStatus,
    InactiveCityError,
    UnknownCityError,
)
from marketplace.discovery.domain.radius_matching import (
    PERMITTED_RADII_KM,
    RadiusFilter,
)
from marketplace.discovery.infrastructure.search_filters import (
    build_combined_search_query,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingId,
    normalize_title,
)

_FAILURE = "Combined search query failed"
_INACTIVE_STATUSES = frozenset({CityStatus.RETIRED.value, CityStatus.MERGED.value})


class CombinedSearchQueryError(RuntimeError):
    """Sanitized failure for PostgreSQL/PostGIS combined search queries."""


def _raise_query_error() -> NoReturn:
    try:
        raise CombinedSearchQueryError(_FAILURE) from None
    except CombinedSearchQueryError as error:
        error.__context__ = None
        raise


def _require_utc(value: object) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        _raise_query_error()
    try:
        return value.astimezone(UTC)
    except OverflowError:
        _raise_query_error()


def _validate_bucket(value: object, radius: RadiusFilter | None) -> int | None:
    if radius is None:
        if value is not None:
            _raise_query_error()
        return None
    if (
        type(value) is not int
        or value not in PERMITTED_RADII_KM
        or value > radius.radius_km
    ):
        _raise_query_error()
    return value


def _extract_city_label(row: Mapping[str, object]) -> str:
    cid, name, region, dup = (
        row["city_id"],
        row["city_name_ru"],
        row["city_region_name"],
        row["duplicate_city_name"],
    )
    if (
        not isinstance(cid, UUID)
        or type(name) is not str
        or not name
        or type(region) is not str
        or not region
        or type(dup) is not bool
    ):
        _raise_query_error()
    return f"{name}, {region}" if dup else name


@dataclass(frozen=True, slots=True, repr=False)
class CombinedSearchMatch:
    """Public-safe combined search match without private coordinates or contacts."""

    listing_id: ListingId
    title: str
    category: ListingCategory
    price: RentalPrice
    city_label: str
    photo_count: int
    created_at: datetime
    distance_bucket_km: int | None

    def __post_init__(self) -> None:
        bucket = self.distance_bucket_km
        if (
            not isinstance(self.listing_id, ListingId)
            or not isinstance(self.category, ListingCategory)
            or not isinstance(self.price, RentalPrice)
            or type(self.title) is not str
            or type(self.city_label) is not str
            or not self.city_label
            or type(self.photo_count) is not int
            or not 0 <= self.photo_count <= 10
            or not isinstance(self.created_at, datetime)
            or self.created_at.tzinfo is not UTC
            or (
                bucket is not None
                and (type(bucket) is not int or bucket not in PERMITTED_RADII_KM)
            )
        ):
            _raise_query_error()


def map_search_match_row(
    row: Mapping[str, object], *, radius: RadiusFilter | None
) -> CombinedSearchMatch:
    """Project one SQL row into a validated public match or fail closed."""
    try:
        raw_id, title, cat, amount, curr, period = (
            row["listing_id"],
            row["title"],
            row["category"],
            row["price_amount"],
            row["price_currency"],
            row["price_period_unit"],
        )
        if (
            row["has_description"] is not True
            or not isinstance(raw_id, UUID)
            or type(title) is not str
            or type(cat) is not str
            or not isinstance(amount, Decimal)
            or type(curr) is not str
            or type(period) is not str
            or type(row["photo_count"]) is not int
        ):
            _raise_query_error()
        return CombinedSearchMatch(
            listing_id=ListingId(raw_id),
            title=normalize_title(title),
            category=ListingCategory(cat),
            price=RentalPrice(amount, Currency(curr), RentalPeriodUnit(period)),
            city_label=_extract_city_label(row),
            photo_count=row["photo_count"],
            created_at=_require_utc(row["created_at"]),
            distance_bucket_km=_validate_bucket(row["distance_bucket_km"], radius),
        )
    except CombinedSearchQueryError:
        raise
    except Exception:
        _raise_query_error()


class PostgresCombinedSearchAdapter:
    """Caller owns the read-only READ COMMITTED transaction under marketplace_app."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_matching(
        self, criteria: SearchCriteria
    ) -> tuple[CombinedSearchMatch, ...]:
        if not isinstance(criteria, SearchCriteria):
            raise SearchCriteriaValidationError(
                "Validated search criteria are required"
            )
        statement = build_combined_search_query(criteria)
        try:
            rows = tuple((await self._session.execute(statement)).mappings().all())
        except Exception:
            _raise_query_error()
        if criteria.city_id is not None:
            if not rows:
                raise UnknownCityError("City is missing from the catalog")
            status_raw = rows[0]["selected_city_status"]
            if status_raw != CityStatus.ACTIVE.value:
                if status_raw in _INACTIVE_STATUSES:
                    raise InactiveCityError("City is unavailable for selection")
                _raise_query_error()
            if len(rows) == 1 and rows[0]["listing_id"] is None:
                return ()
        return tuple(map_search_match_row(row, radius=criteria.radius) for row in rows)
