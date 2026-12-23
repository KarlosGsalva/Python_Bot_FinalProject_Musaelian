from decimal import Decimal
from math import inf, nan, nextafter
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.domain.criteria import (
    SearchCriteria,
    SearchCriteriaValidationError,
)
from marketplace.discovery.domain.location import (
    CityId,
    GeoPoint,
    ListingLocation,
    LocationValidationError,
)
from marketplace.discovery.domain.radius_matching import (
    DistanceCalculationError,
    RadiusFilter,
)

RADII = (1, 3, 5, 10, 25, 50, 100)
CITY_ID = CityId(UUID(int=1))
ORIGIN = GeoPoint(Decimal(0), Decimal(0))
PRIVATE = GeoPoint(Decimal("59.937512"), Decimal("30.308611"))
LOCATION = ListingLocation(CITY_ID, PRIVATE)


def test_radius_is_optional_only_as_a_pair() -> None:
    assert RadiusFilter.from_optional() is None
    with pytest.raises(LocationValidationError):
        RadiusFilter.from_optional(search_center=ORIGIN)
    with pytest.raises(LocationValidationError):
        RadiusFilter.from_optional(radius_km=10)
    with pytest.raises(LocationValidationError):
        RadiusFilter(cast(GeoPoint, ("0", "0")), 10)


@pytest.mark.parametrize("value", [True, False, 1.0, Decimal(1), "1", -1, 0, 2, 7, 101])
def test_radius_rejects_non_presets_and_coercion(value: object) -> None:
    with pytest.raises(LocationValidationError):
        RadiusFilter.from_optional(search_center=ORIGIN, radius_km=cast(int, value))


def test_radius_only_criteria_are_filtered_and_keep_the_center_private() -> None:
    radius = RadiusFilter.from_optional(search_center=PRIVATE, radius_km=3)
    assert radius == RadiusFilter(PRIVATE, 3)
    criteria = SearchCriteria(radius=radius)
    assert not criteria.is_unfiltered
    for value in (radius, criteria):
        assert "59.937512" not in repr(value)
        assert "30.308611" not in repr(value)
    with pytest.raises(SearchCriteriaValidationError):
        SearchCriteria(radius=cast(RadiusFilter, 3))


@pytest.mark.parametrize("radius", RADII)
def test_inclusive_radius_and_bucket_boundaries(radius: int) -> None:
    query = RadiusFilter(ORIGIN, radius)
    boundary = radius * 1000.0
    below = nextafter(boundary, -inf)
    assert query.matching_bucket_km(LOCATION, lambda a, b: below) == radius
    assert query.matching_bucket_km(LOCATION, lambda a, b: boundary) == radius
    above = nextafter(boundary, inf)
    assert query.matching_bucket_km(LOCATION, lambda a, b: above) is None
    next_bucket = next((km for km in RADII if km > radius), None)
    assert (
        RadiusFilter(ORIGIN, 100).matching_bucket_km(LOCATION, lambda a, b: above)
        == next_bucket
    )


@pytest.mark.parametrize("radius", RADII)
def test_zero_distance_matches_every_preset_in_first_bucket(radius: int) -> None:
    query = RadiusFilter(PRIVATE, radius)
    assert query.matching_bucket_km(LOCATION, GeoPoint.distance_m_to) == 1


def test_bucket_uses_one_measurement_of_the_explicit_points() -> None:
    calls: list[tuple[GeoPoint, GeoPoint]] = []

    def measure(center: GeoPoint, candidate: GeoPoint) -> float:
        calls.append((center, candidate))
        return 3000.01

    query = RadiusFilter(ORIGIN, 25)
    assert query.matching_bucket_km(LOCATION, measure) == 5
    assert calls == [(ORIGIN, PRIVATE)]
    assert query.matching_bucket_km(ListingLocation(CITY_ID), measure) is None
    assert calls == [(ORIGIN, PRIVATE)]
    with pytest.raises(LocationValidationError):
        query.matching_bucket_km(cast(ListingLocation, None), measure)


@pytest.mark.parametrize("distance", [-0.001, inf, -inf, nan, True, None, "10.5"])
def test_invalid_measurement_is_a_failure_without_disclosure(distance: object) -> None:
    with pytest.raises(DistanceCalculationError) as error:
        RadiusFilter(ORIGIN, 10).matching_bucket_km(
            LOCATION, lambda a, b: cast(float, distance)
        )
    assert str(distance) not in str(error.value)


def test_calculator_exception_is_sanitized_and_distinct_from_a_non_match() -> None:
    def unavailable(center: GeoPoint, candidate: GeoPoint) -> float:
        raise RuntimeError(f"Failed at {candidate.latitude}")

    with pytest.raises(DistanceCalculationError) as error:
        RadiusFilter(ORIGIN, 1).matching_bucket_km(LOCATION, unavailable)
    assert "59.937512" not in str(error.value)
    assert error.value.__suppress_context__


def test_wgs84_mean_sphere_includes_the_100_km_counterexample() -> None:
    point = GeoPoint(Decimal("0.000809"), Decimal("0.899320"))
    assert ORIGIN.distance_m_to(point) == pytest.approx(99999.999565, abs=1e-6)
    location = ListingLocation(CITY_ID, point)
    assert (
        RadiusFilter(ORIGIN, 100).matching_bucket_km(location, GeoPoint.distance_m_to)
        == 100
    )
    assert (
        RadiusFilter(ORIGIN, 50).matching_bucket_km(location, GeoPoint.distance_m_to)
        is None
    )


def test_high_latitude_reference_distance() -> None:
    center = GeoPoint(Decimal(60), Decimal(0))
    point = GeoPoint(Decimal(60), Decimal(1))
    assert center.distance_m_to(point) == pytest.approx(55597.010615, abs=1e-6)


def test_non_equatorial_antipodes_retain_millimeter_accuracy() -> None:
    center = GeoPoint(Decimal(10), Decimal(0))
    opposite = GeoPoint(Decimal(-10), Decimal(180))
    assert center.distance_m_to(opposite) == pytest.approx(20015114.352234, abs=0.001)
