"""Radius matching shared by interactive discovery and saved searches."""

from collections.abc import Callable
from dataclasses import dataclass, field
from math import isfinite

from marketplace.discovery.domain.location import (
    GeoPoint,
    ListingLocation,
    LocationValidationError,
)

PERMITTED_RADII_KM = (1, 3, 5, 10, 25, 50, 100)
type DistanceCalculator = Callable[[GeoPoint, GeoPoint], float]


class DistanceCalculationError(RuntimeError):
    """The calculator failed to provide a usable distance in meters."""


def _measure_m(
    calculate: DistanceCalculator, center: GeoPoint, coordinates: GeoPoint
) -> float:
    try:
        distance = calculate(center, coordinates)
        if type(distance) in (float, int) and isfinite(distance) and distance >= 0:
            return distance
    except Exception:
        # Calculator errors may contain private positions.
        raise DistanceCalculationError("Distance calculation failed") from None
    raise DistanceCalculationError("Invalid distance measurement")


@dataclass(frozen=True, slots=True)
class RadiusFilter:
    """An explicit search center and one permitted radius in kilometers."""

    search_center: GeoPoint = field(repr=False)
    radius_km: int

    def __post_init__(self) -> None:
        if not isinstance(self.search_center, GeoPoint):
            raise LocationValidationError("A validated search center is required")
        if type(self.radius_km) is not int or self.radius_km not in PERMITTED_RADII_KM:
            raise LocationValidationError("Radius must be an integer kilometer preset")

    @classmethod
    def from_optional(
        cls, *, search_center: GeoPoint | None = None, radius_km: int | None = None
    ) -> RadiusFilter | None:
        if search_center is None and radius_km is None:
            return None
        if search_center is None or radius_km is None:
            raise LocationValidationError("Search center and radius must be paired")
        return cls(search_center, radius_km)

    def matching_bucket_km(
        self, location: ListingLocation, calculate: DistanceCalculator
    ) -> int | None:
        """Return None for a non-match. Only interactive summaries may show the band."""
        if not isinstance(location, ListingLocation):
            raise LocationValidationError("A validated listing location is required")
        if location.coordinates is None:
            return None
        distance_m = _measure_m(calculate, self.search_center, location.coordinates)
        if distance_m > self.radius_km * 1000.0:
            return None
        return next(km for km in PERMITTED_RADII_KM if distance_m <= km * 1000.0)
