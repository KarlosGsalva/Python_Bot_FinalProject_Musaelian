"""Exact city membership shared by interactive and saved searches."""

from dataclasses import dataclass

from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    InactiveCityError,
    ListingLocation,
    LocationValidationError,
)
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    is_publicly_eligible,
)


@dataclass(frozen=True, slots=True)
class CityFilter:
    """Validate identity only. Resolve new selections through the active catalog."""

    city_id: CityId

    def __post_init__(self) -> None:
        if not isinstance(self.city_id, CityId):
            raise LocationValidationError("A validated city ID is required")

    @classmethod
    def from_active_city(cls, city: CityCatalogEntry) -> CityFilter:
        if not isinstance(city, CityCatalogEntry):
            raise LocationValidationError("A validated catalog entry is required")
        if city.status is not CityStatus.ACTIVE:
            raise InactiveCityError("City is unavailable for selection")
        return cls(city.city_id)

    def matches(self, location: ListingLocation) -> bool:
        _require_location(location)
        return location.city_id == self.city_id


def _require_location(location: ListingLocation) -> None:
    if not isinstance(location, ListingLocation):
        raise LocationValidationError("A validated listing location is required")


def _validate_city_filter(city_filter: CityFilter | None) -> None:
    if city_filter is not None and not isinstance(city_filter, CityFilter):
        raise LocationValidationError("A validated city filter is required")


def matches_city_filter(
    city_filter: CityFilter | None, location: ListingLocation
) -> bool:
    _validate_city_filter(city_filter)
    if city_filter is None:
        _require_location(location)
        return True
    return city_filter.matches(location)


def matches_eligible_city(
    city_filter: CityFilter | None,
    *,
    availability: ListingAvailabilityState | None,
    location: ListingLocation | None,
) -> bool:
    """Apply LST-005 before matching the listing's city."""
    _validate_city_filter(city_filter)
    if availability is not None and not isinstance(
        availability, ListingAvailabilityState
    ):
        raise LocationValidationError(
            "A validated listing availability state is required"
        )
    if location is not None:
        _require_location(location)
    if not is_publicly_eligible(availability) or location is None:
        return False
    return matches_city_filter(city_filter, location)
