"""Restore private bounded snapshots for the application search port."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.discovery.domain.criteria import SearchCriteriaValidationError
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
    InactiveCityError,
    ListingLocation,
    UnknownCityError,
)
from marketplace.discovery.domain.matching import SearchCandidate
from marketplace.discovery.domain.results import SearchRequest, SearchRow
from marketplace.discovery.infrastructure.search_pagination import build_page_query
from marketplace.discovery.infrastructure.search_query import (
    _raise_query_error,
    map_search_match_row,
)
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)


def _selected(rows: Sequence[Mapping[str, Any]]) -> Sequence[Mapping[str, Any]]:
    if not rows:
        raise UnknownCityError("City is missing from the catalog")
    try:
        statuses = {CityStatus(row["selected_city_status"]) for row in rows}
        if len(statuses) != 1:
            _raise_query_error()
        (status,) = statuses
        sentinel = len(rows) == 1 and rows[0]["listing_id"] is None
        if sentinel and any(
            v is not None for k, v in rows[0].items() if k != "selected_city_status"
        ):
            _raise_query_error()
        if status is not CityStatus.ACTIVE and not sentinel:
            _raise_query_error()
    except Exception:
        _raise_query_error()
    if status is not CityStatus.ACTIVE:
        raise InactiveCityError("City is unavailable for selection")
    return () if sentinel else rows


def _restore(row: Mapping[str, Any], request: SearchRequest) -> SearchRow:
    radius = request.criteria.radius
    match = map_search_match_row(row, radius=radius)
    target = row["merged_into_city_id"]
    city = CityCatalogEntry(
        CityId(row["catalog_id"]),
        row["country_code"],
        row["city_name_ru"],
        row["city_region_name"],
        CityStatus(row["city_status"]),
        CityId(target) if target is not None else None,
    )
    state = ListingAvailabilityState(
        match.listing_id,
        ListingStatus(row["status"]),
        row["content_version"],
        row["approved_content_version"],
        row["is_active"],
        row["is_restricted"],
    )
    point = None
    distance = None
    if radius is not None:
        lat, lon = row["private_latitude"], row["private_longitude"]
        if not isinstance(lat, Decimal) or not isinstance(lon, Decimal):
            _raise_query_error()
        point = GeoPoint(lat, lon)
        distance = row["distance_m"]
    candidate = SearchCandidate(
        state,
        match.title,
        row["description"],
        match.price,
        ListingLocation(CityId(row["city_id"]), point),
    )
    restored = SearchRow(
        candidate,
        match.category,
        match.created_at,
        city,
        row["duplicate_city_name"],
        match.photo_count,
        distance,
    )
    if radius is not None:
        summary = restored.summary(request.criteria)
        if summary is None or summary.distance_bucket_km != match.distance_bucket_km:
            _raise_query_error()
    return restored


class PostgresListingSearch:
    """One bounded statement inside the caller-owned read-only READ COMMITTED transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]:
        if not isinstance(request, SearchRequest):
            raise SearchCriteriaValidationError("Validated search request is required")
        try:
            result = await self._session.execute(build_page_query(request))
            rows = tuple(dict(row) for row in result.mappings().all())
        except Exception:
            _raise_query_error()
        selected = _selected(rows) if request.criteria.city_id is not None else rows
        try:
            fetched = tuple(_restore(row, request) for row in selected)
            request.page(fetched)
            return fetched
        except UnknownCityError, InactiveCityError:
            raise
        except Exception:
            _raise_query_error()
