from asyncio import run
from collections.abc import Callable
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

InMemoryCityCatalog = cast(
    Callable[[tuple[CityCatalogEntry, ...]], CityCatalogPort],
    run_path(str(Path(__file__).with_name("in_memory.py")))["InMemoryCityCatalog"],
)

KURSK = CityCatalogEntry(
    CityId(UUID(int=1)),
    "RU",
    "Железногорск",
    "Курская область",
    center=GeoPoint(Decimal("52.339"), Decimal("35.351")),
    max_radius_km=10,
)
KRASNOYARSK = CityCatalogEntry(
    CityId(UUID(int=2)), "RU", "Железногорск", "Красноярский край"
)
MINSK = CityCatalogEntry(CityId(UUID(int=3)), "BY", "Минск", "Минская область")
RETIRED = CityCatalogEntry(
    CityId(UUID(int=4)), "BY", "Минск", "Историческое название", CityStatus.RETIRED
)
MERGED = CityCatalogEntry(
    CityId(UUID(int=5)),
    "RU",
    "Посёлок",
    "Курская область",
    CityStatus.MERGED,
    merged_into_city_id=KURSK.city_id,
)


@pytest.fixture
def catalog() -> CityCatalogService:
    return CityCatalogService(
        InMemoryCityCatalog((KURSK, KRASNOYARSK, MINSK, RETIRED, MERGED))
    )


def test_active_city_can_be_selected(catalog: CityCatalogService) -> None:
    assert run(catalog.resolve_active_city(KURSK.city_id)) is KURSK


def test_unknown_city_rejected_for_selection_and_existing_reads(
    catalog: CityCatalogService,
) -> None:
    missing = CityId(UUID(int=6))
    with pytest.raises(UnknownCityError):
        run(catalog.resolve_active_city(missing))
    with pytest.raises(UnknownCityError):
        run(catalog.resolve_existing_city(missing))


@pytest.mark.parametrize("city", [RETIRED, MERGED])
def test_inactive_city_rejected_for_selection_but_preserved_for_existing_reads(
    catalog: CityCatalogService, city: CityCatalogEntry
) -> None:
    with pytest.raises(InactiveCityError):
        run(catalog.resolve_active_city(city.city_id))
    with pytest.raises(InactiveCityError):
        run(catalog.validate_location(city.city_id))

    assert run(catalog.resolve_existing_city(city.city_id)) is city


def test_catalog_requires_validated_city_id(catalog: CityCatalogService) -> None:
    with pytest.raises(LocationValidationError):
        run(catalog.resolve_existing_city(cast(CityId, UUID(int=1))))


def test_catalog_validates_listing_location(catalog: CityCatalogService) -> None:
    assert run(catalog.validate_location(KURSK.city_id)) == ListingLocation(
        KURSK.city_id
    )
    assert run(
        catalog.validate_location(KURSK.city_id, KURSK.center)
    ) == ListingLocation(KURSK.city_id, KURSK.center)
    with pytest.raises(LocationValidationError):
        run(
            catalog.validate_location(
                KURSK.city_id, GeoPoint(Decimal("0"), Decimal("0"))
            )
        )


def test_selectable_cities_disambiguate_active_duplicates(
    catalog: CityCatalogService,
) -> None:
    assert run(catalog.list_selectable_cities()) == (
        (KURSK, "Железногорск, Курская область"),
        (KRASNOYARSK, "Железногорск, Красноярский край"),
        (MINSK, "Минск"),
    )


def test_selectable_cities_forward_country_and_query_filters(
    catalog: CityCatalogService,
) -> None:
    assert run(catalog.list_selectable_cities(country_code="BY")) == ((MINSK, "Минск"),)
    assert run(catalog.list_selectable_cities(query="ЖЕЛЕЗНО")) == (
        (KURSK, "Железногорск, Курская область"),
        (KRASNOYARSK, "Железногорск, Красноярский край"),
    )
    assert run(catalog.list_selectable_cities(country_code="BY", query="ЖЕЛЕЗНО")) == ()
