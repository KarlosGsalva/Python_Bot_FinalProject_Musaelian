"""City catalog lookup and location selection use cases."""

from collections import Counter
from typing import Protocol

from marketplace.discovery.domain.city_matching import CityFilter
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
    InactiveCityError,
    ListingLocation,
    LocationValidationError,
    UnknownCityError,
    validate_listing_location,
)


class CityCatalogPort(Protocol):
    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None: ...

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]: ...


class CityCatalogService:
    def __init__(self, catalog: CityCatalogPort) -> None:
        self._catalog = catalog

    async def resolve_active_city(self, city_id: CityId) -> CityCatalogEntry:
        city = await self.resolve_existing_city(city_id)
        if city.status is not CityStatus.ACTIVE:
            raise InactiveCityError("City is unavailable for selection")
        return city

    async def resolve_city_filter(self, city_id: CityId | None) -> CityFilter | None:
        """Resolve a new interactive or saved-search selection without redirects."""
        if city_id is None:
            return None
        city = await self.resolve_active_city(city_id)
        return CityFilter.from_active_city(city)

    async def resolve_existing_city(self, city_id: CityId) -> CityCatalogEntry:
        """Read the exact catalog reference, including retired and merged cities."""
        if not isinstance(city_id, CityId):
            raise LocationValidationError("A validated city ID is required")
        city = await self._catalog.get_by_id(city_id)
        if city is None:
            raise UnknownCityError("City is missing from the catalog")
        return city

    async def validate_location(
        self, city_id: CityId, coordinates: GeoPoint | None = None
    ) -> ListingLocation:
        city = await self.resolve_active_city(city_id)
        return validate_listing_location(city, coordinates)

    async def list_selectable_cities(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[tuple[CityCatalogEntry, str], ...]:
        cities = await self._catalog.list_active(country_code=country_code, query=query)
        counts = Counter(city.name_ru for city in cities)
        return tuple(
            (city, city.disambiguated_label(duplicate_name=counts[city.name_ru] > 1))
            for city in cities
        )
