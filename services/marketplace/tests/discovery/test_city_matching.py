from asyncio import run
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.application.catalog import (
    CityCatalogPort,
    CityCatalogService,
)
from marketplace.discovery.domain.city_matching import (
    CityFilter,
    matches_city_filter,
    matches_eligible_city,
)
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
    InactiveCityError,
    ListingLocation,
    LocationValidationError,
    UnknownCityError,
)
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.values import ListingId

InMemoryCityCatalog = cast(
    Callable[[tuple[CityCatalogEntry, ...]], CityCatalogPort],
    run_path(str(Path(__file__).with_name("in_memory.py")))["InMemoryCityCatalog"],
)

CENTER = GeoPoint(Decimal("52.339"), Decimal("35.351"))
CITY = CityCatalogEntry(
    CityId(UUID(int=1)),
    "RU",
    "Железногорск",
    "Курская область",
    center=CENTER,
    max_radius_km=10,
)
NAMESAKE = CityCatalogEntry(
    CityId(UUID(int=2)), "RU", CITY.name_ru, "Красноярский край"
)
RETIRED = replace(
    CITY, city_id=CityId(UUID(int=3)), name_ru="Старый город", status=CityStatus.RETIRED
)
MERGED = CityCatalogEntry(
    CityId(UUID(int=4)),
    "RU",
    "Посёлок",
    CITY.region_name,
    CityStatus.MERGED,
    merged_into_city_id=CITY.city_id,
)
CITY_ONLY = ListingLocation(CITY.city_id)
INVALID_IDS = [CITY.city_id.value, CITY.name_ru, False, 0]
PUBLIC = ListingAvailabilityState(
    ListingId(UUID(int=5)),
    ListingStatus.APPROVED,
    content_version=2,
    approved_content_version=2,
    is_active=True,
)


@pytest.mark.parametrize(
    "coordinates", [None, CENTER, GeoPoint(Decimal("0"), Decimal("0"))]
)
def test_city_membership_uses_only_exact_id(coordinates: GeoPoint | None) -> None:
    selected = CityFilter.from_active_city(CITY)
    restored = CityFilter(CityId(UUID(int=1)))
    assert selected == restored
    for criterion in (selected, restored):
        assert matches_city_filter(
            criterion, ListingLocation(CITY.city_id, coordinates)
        )
        for other in (NAMESAKE, MERGED):
            location = ListingLocation(other.city_id, coordinates)
            assert not matches_city_filter(criterion, location)
            assert matches_city_filter(None, location)


def test_city_only_match_does_not_supply_catalog_center() -> None:
    assert CityFilter.from_active_city(CITY).matches(CITY_ONLY)
    assert CITY_ONLY.coordinates is None


@pytest.mark.parametrize("city", [RETIRED, MERGED])
def test_selection_rejects_inactive_city(city: CityCatalogEntry) -> None:
    with pytest.raises(InactiveCityError):
        CityFilter.from_active_city(city)


@pytest.mark.parametrize("value", [None, *INVALID_IDS])
def test_filter_requires_validated_id_or_catalog_entry(value: object) -> None:
    with pytest.raises(LocationValidationError):
        CityFilter(cast(CityId, value))
    with pytest.raises(LocationValidationError):
        CityFilter.from_active_city(cast(CityCatalogEntry, value))


def test_matching_rejects_invalid_filter_and_location_without_disclosure() -> None:
    criterion = CityFilter.from_active_city(CITY)
    with pytest.raises(LocationValidationError):
        matches_city_filter(cast(CityFilter, CITY.city_id), CITY_ONLY)
    invalid = cast(ListingLocation, (CENTER.latitude, CENTER.longitude))
    with pytest.raises(LocationValidationError) as error:
        criterion.matches(invalid)
    with pytest.raises(LocationValidationError) as omitted_error:
        matches_city_filter(None, invalid)
    for output in (repr(criterion), str(error.value), str(omitted_error.value)):
        assert "52.339" not in output
        assert "35.351" not in output


@pytest.mark.parametrize(
    "availability",
    [
        None,
        replace(PUBLIC, status=ListingStatus.DRAFT),
        replace(PUBLIC, status=ListingStatus.PENDING_MODERATION),
        replace(PUBLIC, status=ListingStatus.REJECTED),
        replace(PUBLIC, approved_content_version=None),
        replace(PUBLIC, approved_content_version=1),
        replace(PUBLIC, is_active=False),
        replace(PUBLIC, is_restricted=True),
    ],
)
@pytest.mark.parametrize("criterion", [None, CityFilter(CITY.city_id)])
def test_city_matching_cannot_override_public_eligibility(
    availability: ListingAvailabilityState | None, criterion: CityFilter | None
) -> None:
    assert not matches_eligible_city(
        criterion, availability=availability, location=CITY_ONLY
    )


def test_public_listing_needs_location_and_must_match_requested_city() -> None:
    criterion = CityFilter(CITY.city_id)
    other = ListingLocation(NAMESAKE.city_id, CENTER)
    for selected in (criterion, None):
        assert not matches_eligible_city(selected, availability=PUBLIC, location=None)
        assert matches_eligible_city(selected, availability=PUBLIC, location=CITY_ONLY)
    assert not matches_eligible_city(criterion, availability=PUBLIC, location=other)
    assert matches_eligible_city(None, availability=PUBLIC, location=other)


def test_malformed_inputs_are_rejected_even_for_missing_listings() -> None:
    with pytest.raises(LocationValidationError):
        matches_eligible_city(cast(CityFilter, False), availability=None, location=None)
    with pytest.raises(LocationValidationError):
        matches_eligible_city(
            None, availability=cast(ListingAvailabilityState, False), location=None
        )
    with pytest.raises(LocationValidationError):
        matches_eligible_city(
            None, availability=None, location=cast(ListingLocation, False)
        )


@pytest.fixture
def catalog() -> CityCatalogService:
    return CityCatalogService(InMemoryCityCatalog((CITY, NAMESAKE, RETIRED, MERGED)))


def test_catalog_resolves_exact_active_city(catalog: CityCatalogService) -> None:
    for city in (CITY, NAMESAKE):
        assert run(catalog.resolve_city_filter(city.city_id)) == CityFilter(
            city.city_id
        )
    with pytest.raises(UnknownCityError):
        run(catalog.resolve_city_filter(CityId(UUID(int=99))))
    for city in (RETIRED, MERGED):
        with pytest.raises(InactiveCityError):
            run(catalog.resolve_city_filter(city.city_id))


class FailingCatalog:
    def __init__(self) -> None:
        self.lookups: list[CityId] = []
        self.failure = OSError("Catalog unavailable")

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        self.lookups.append(city_id)
        raise self.failure

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        raise AssertionError("Unexpected catalog listing")


def test_only_supplied_valid_ids_trigger_lookup_and_failures_propagate() -> None:
    port = FailingCatalog()
    service = CityCatalogService(port)
    assert run(service.resolve_city_filter(None)) is None
    for value in INVALID_IDS:
        with pytest.raises(LocationValidationError):
            run(service.resolve_city_filter(cast(CityId, value)))
    assert port.lookups == []
    with pytest.raises(OSError) as error:
        run(service.resolve_city_filter(CITY.city_id))
    assert error.value is port.failure
    assert port.lookups == [CITY.city_id]
