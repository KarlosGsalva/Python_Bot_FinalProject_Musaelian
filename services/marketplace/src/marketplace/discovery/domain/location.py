"""City catalog entries and private listing locations."""

import re
from dataclasses import dataclass, field
from decimal import Context, Decimal
from enum import Enum
from math import atan2, cos, hypot, radians, sin
from unicodedata import category
from uuid import UUID

_WGS84_SEMI_MAJOR_M = 6_378_137.0
_WGS84_SEMI_MINOR_M = _WGS84_SEMI_MAJOR_M * (1 - 1 / 298.257223563)
_MEAN_RADIUS_M = (2 * _WGS84_SEMI_MAJOR_M + _WGS84_SEMI_MINOR_M) / 3
_COORDINATE_QUANTUM = Decimal("0.000001")
_ZERO_COORDINATE = Decimal("0.000000")


class LocationValidationError(ValueError):
    """A city reference or geographic position is invalid."""


class UnknownCityError(LocationValidationError):
    """The city reference does not exist in the catalog."""


class InactiveCityError(LocationValidationError):
    """The city is unavailable for new location selections."""


@dataclass(frozen=True, slots=True)
class CityId:
    value: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.value, UUID):
            raise LocationValidationError("City ID must be a UUID")


class CityStatus(Enum):
    ACTIVE = "ACTIVE"
    RETIRED = "RETIRED"
    MERGED = "MERGED"


def _normalize_coordinate(value: Decimal, limit: int, name: str) -> Decimal:
    if type(value) is not Decimal:
        raise LocationValidationError(f"{name} must be an exact Decimal")
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int):
        raise LocationValidationError(f"{name} must be finite")
    if not -limit <= value <= limit:
        raise LocationValidationError(f"{name} is outside the geographic range")
    if exponent < -6:
        raise LocationValidationError(f"{name} must have at most 6 fractional digits")
    if value.is_zero():
        return _ZERO_COORDINATE
    return value.quantize(_COORDINATE_QUANTUM, context=Context(prec=9))


@dataclass(frozen=True, slots=True)
class GeoPoint:
    latitude: Decimal = field(repr=False)
    longitude: Decimal = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "latitude", _normalize_coordinate(self.latitude, 90, "Latitude")
        )
        object.__setattr__(
            self, "longitude", _normalize_coordinate(self.longitude, 180, "Longitude")
        )

    def distance_km_to(self, other: GeoPoint) -> float:
        return self.distance_m_to(other) / 1000.0

    def distance_m_to(self, other: GeoPoint) -> float:
        """Reference great-circle distance on the WGS84 mean sphere."""
        latitude = radians(float(self.latitude))
        other_latitude = radians(float(other.latitude))
        longitude_delta = radians(float(other.longitude) - float(self.longitude))
        # atan2 of the cross-product magnitude and dot product stays stable
        # near antipodes, where the Haversine can round to one.
        projected = cos(other_latitude) * cos(longitude_delta)
        east = cos(other_latitude) * sin(longitude_delta)
        north = cos(latitude) * sin(other_latitude) - sin(latitude) * projected
        dot = sin(latitude) * sin(other_latitude) + cos(latitude) * projected
        return _MEAN_RADIUS_M * atan2(hypot(east, north), dot)


def _normalize_city_text(value: str, limit: int, name: str) -> str:
    if not isinstance(value, str) or any(
        category(character) in {"Cc", "Zl", "Zp", "Cs"} for character in value
    ):
        raise LocationValidationError(f"{name} must be single-line text")
    normalized = value.strip()
    if not 1 <= len(normalized) <= limit:
        raise LocationValidationError(f"{name} must contain 1 to {limit} characters")
    return normalized


@dataclass(frozen=True, slots=True)
class CityCatalogEntry:
    city_id: CityId
    country_code: str
    name_ru: str
    region_name: str
    status: CityStatus = CityStatus.ACTIVE
    merged_into_city_id: CityId | None = None
    center: GeoPoint | None = None
    max_radius_km: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.city_id, CityId):
            raise LocationValidationError("A validated city ID is required")
        if not isinstance(self.country_code, str) or not re.fullmatch(
            r"[A-Z]{2}", self.country_code
        ):
            raise LocationValidationError(
                "Country code must be two uppercase ASCII letters"
            )
        if not isinstance(self.status, CityStatus):
            raise LocationValidationError("A valid city status is required")
        self._validate_merge_target()
        self._validate_reference_area()
        object.__setattr__(
            self, "name_ru", _normalize_city_text(self.name_ru, 100, "City name")
        )
        object.__setattr__(
            self,
            "region_name",
            _normalize_city_text(self.region_name, 120, "Region name"),
        )

    def _validate_merge_target(self) -> None:
        target = self.merged_into_city_id
        if self.status is CityStatus.MERGED:
            if not isinstance(target, CityId) or target == self.city_id:
                raise LocationValidationError(
                    "A merged city requires a different target city"
                )
        elif target is not None:
            raise LocationValidationError("Only a merged city can have a merge target")

    def _validate_reference_area(self) -> None:
        if self.center is not None and not isinstance(self.center, GeoPoint):
            raise LocationValidationError("City center must be a validated GeoPoint")
        radius = self.max_radius_km
        if radius is None:
            return
        if type(radius) is not int or not 1 <= radius <= 500:
            raise LocationValidationError(
                "City radius must be an integer from 1 to 500 km"
            )
        if self.center is None:
            raise LocationValidationError("City radius requires a reference center")

    def disambiguated_label(self, *, duplicate_name: bool) -> str:
        return f"{self.name_ru}, {self.region_name}" if duplicate_name else self.name_ru


@dataclass(frozen=True, slots=True)
class ListingLocation:
    city_id: CityId
    coordinates: GeoPoint | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.city_id, CityId):
            raise LocationValidationError("A validated city ID is required")
        if self.coordinates is not None and not isinstance(self.coordinates, GeoPoint):
            raise LocationValidationError(
                "Listing coordinates must be a validated GeoPoint"
            )

    @property
    def has_coordinates(self) -> bool:
        return self.coordinates is not None


def validate_listing_location(
    city: CityCatalogEntry, coordinates: GeoPoint | None = None
) -> ListingLocation:
    if not isinstance(city, CityCatalogEntry) or city.status is not CityStatus.ACTIVE:
        raise InactiveCityError("An active catalog city is required")
    location = ListingLocation(city.city_id, coordinates)
    if (
        coordinates is not None
        and city.center is not None
        and city.max_radius_km is not None
        and coordinates.distance_km_to(city.center) > city.max_radius_km
    ):
        raise LocationValidationError("Listing coordinates are outside the city radius")
    return location
