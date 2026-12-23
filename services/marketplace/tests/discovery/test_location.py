import ast
from dataclasses import replace
from decimal import Decimal, localcontext
from math import pi
from pathlib import Path
from sys import stdlib_module_names
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
    InactiveCityError,
    ListingLocation,
    LocationValidationError,
    validate_listing_location,
)

CITY_ID = CityId(UUID(int=1))
OTHER_ID = CityId(UUID(int=2))
CITY = CityCatalogEntry(CITY_ID, "RU", "Казань", "Татарстан")
ORIGIN = GeoPoint(Decimal("0"), Decimal("0"))


@pytest.mark.parametrize(("latitude", "longitude"), [("90", "180"), ("-90", "-180")])
def test_coordinate_boundaries(latitude: str, longitude: str) -> None:
    point = GeoPoint(Decimal(latitude), Decimal(longitude))

    assert str(point.latitude) == f"{latitude}.000000"
    assert str(point.longitude) == f"{longitude}.000000"


def test_coordinate_scale_and_zero_are_canonical() -> None:
    with localcontext(prec=1):
        point = GeoPoint(Decimal("-0"), Decimal("12.34"))

    assert str(point.latitude) == "0.000000"
    assert str(point.longitude) == "12.340000"
    assert ORIGIN == GeoPoint(Decimal("0.0"), Decimal("-0.000000"))


@pytest.mark.parametrize(
    "value",
    [
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        Decimal("1.2345678"),
        Decimal("0.0000000"),
        0.0,
        0,
        False,
        "0",
        None,
    ],
)
def test_each_coordinate_requires_finite_exact_decimal_at_supported_scale(
    value: object,
) -> None:
    invalid = cast(Decimal, value)
    with pytest.raises(LocationValidationError):
        GeoPoint(invalid, Decimal("0"))
    with pytest.raises(LocationValidationError):
        GeoPoint(Decimal("0"), invalid)


@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [
        ("-90.000001", "0"),
        ("90.000001", "0"),
        ("0", "-180.000001"),
        ("0", "180.000001"),
    ],
)
def test_out_of_range_coordinates_are_rejected(latitude: str, longitude: str) -> None:
    with pytest.raises(LocationValidationError):
        GeoPoint(Decimal(latitude), Decimal(longitude))


def test_great_circle_distance_handles_antipodes_and_date_line() -> None:
    antipode = GeoPoint(Decimal("0"), Decimal("180"))
    east = GeoPoint(Decimal("0"), Decimal("179"))
    west = GeoPoint(Decimal("0"), Decimal("-179"))

    assert ORIGIN.distance_km_to(ORIGIN) == 0.0
    assert ORIGIN.distance_km_to(antipode) == pytest.approx(
        pi * 6371.00877141506, abs=1e-8
    )
    assert east.distance_km_to(west) == pytest.approx(
        pi * 6371.00877141506 / 90, abs=1e-8
    )
    assert east.distance_km_to(west) == pytest.approx(west.distance_km_to(east))


def test_representations_and_radius_error_keep_coordinates_private() -> None:
    private = GeoPoint(Decimal("12.345678"), Decimal("-65.432109"))
    listing = ListingLocation(CITY_ID, private)
    nearby = replace(CITY, center=ORIGIN, max_radius_km=1)

    with pytest.raises(LocationValidationError) as error:
        validate_listing_location(nearby, private)

    assert repr(private) == "GeoPoint()"
    assert "coordinates" not in repr(listing)
    for output in (
        repr(listing),
        repr(replace(CITY, center=private)),
        str(error.value),
    ):
        assert "12.345678" not in output
        assert "-65.432109" not in output


def test_city_id_requires_uuid() -> None:
    with pytest.raises(LocationValidationError):
        CityId(cast(UUID, str(CITY_ID.value)))
    with pytest.raises(LocationValidationError):
        replace(CITY, city_id=cast(CityId, CITY_ID.value))
    with pytest.raises(LocationValidationError):
        ListingLocation(cast(CityId, CITY_ID.value))


@pytest.mark.parametrize("country_code", ["ru", "R", "RUS", " R", "RФ", "R1", None])
def test_city_country_code_requires_two_uppercase_ascii_letters(
    country_code: object,
) -> None:
    with pytest.raises(LocationValidationError):
        replace(CITY, country_code=cast(str, country_code))


@pytest.mark.parametrize(
    "value",
    [
        "",
        "  ",
        "\nКазань",
        "Ка\tзань",
        "Ка\x00зань",
        "Ка\u2028зань",
        "Ка\u2029зань",
        "Ка\ud800зань",
        None,
    ],
)
def test_city_and_region_names_require_nonempty_single_line_text(value: object) -> None:
    with pytest.raises(LocationValidationError):
        replace(CITY, name_ru=cast(str, value))
    with pytest.raises(LocationValidationError):
        replace(CITY, region_name=cast(str, value))


def test_city_and_region_text_lengths_apply_after_trimming() -> None:
    city = replace(CITY, name_ru=f" {'а' * 100} ", region_name=f" {'б' * 120} ")
    assert city.name_ru == "а" * 100
    assert city.region_name == "б" * 120

    with pytest.raises(LocationValidationError):
        replace(CITY, name_ru="а" * 101)
    with pytest.raises(LocationValidationError):
        replace(CITY, region_name="б" * 121)


def test_city_status_and_merge_rules() -> None:
    assert CITY.status is CityStatus.ACTIVE
    assert replace(CITY, status=CityStatus.RETIRED).merged_into_city_id is None
    merged = replace(CITY, status=CityStatus.MERGED, merged_into_city_id=OTHER_ID)
    assert merged.merged_into_city_id == OTHER_ID

    with pytest.raises(LocationValidationError):
        replace(CITY, status=cast(CityStatus, "ACTIVE"))


@pytest.mark.parametrize(
    ("status", "target"),
    [
        (CityStatus.ACTIVE, OTHER_ID),
        (CityStatus.RETIRED, OTHER_ID),
        (CityStatus.MERGED, None),
        (CityStatus.MERGED, CITY_ID),
        (CityStatus.MERGED, CITY_ID.value),
    ],
)
def test_city_merge_target_must_be_a_different_city_and_only_used_for_merges(
    status: CityStatus, target: object
) -> None:
    with pytest.raises(LocationValidationError):
        replace(CITY, status=status, merged_into_city_id=cast(CityId | None, target))


@pytest.mark.parametrize("radius", [0, -1, 501, True, 1.0, "1"])
def test_city_radius_is_an_integer_between_1_and_500(radius: object) -> None:
    with pytest.raises(LocationValidationError):
        replace(CITY, center=ORIGIN, max_radius_km=cast(int, radius))


def test_city_radius_requires_valid_center() -> None:
    with pytest.raises(LocationValidationError):
        replace(CITY, max_radius_km=1)
    with pytest.raises(LocationValidationError):
        replace(CITY, center=cast(GeoPoint, ("0", "0")))
    assert replace(CITY, center=ORIGIN, max_radius_km=500).max_radius_km == 500


def test_city_only_location_ignores_catalog_center() -> None:
    city = replace(CITY, center=ORIGIN, max_radius_km=1)

    location = validate_listing_location(city)

    assert location.city_id == CITY_ID
    assert location.coordinates is None
    assert not location.has_coordinates


def test_supplied_coordinates_are_validated_against_optional_city_radius() -> None:
    city = replace(CITY, center=ORIGIN, max_radius_km=1)
    inside = GeoPoint(Decimal("0.005"), Decimal("0"))
    outside = GeoPoint(Decimal("0.010"), Decimal("0"))

    location = validate_listing_location(city, inside)
    assert location.coordinates is inside
    assert location.has_coordinates
    with pytest.raises(LocationValidationError):
        validate_listing_location(city, outside)
    assert validate_listing_location(CITY, outside).coordinates is outside
    assert (
        validate_listing_location(replace(CITY, center=ORIGIN), outside).coordinates
        is outside
    )


def test_location_requires_validated_coordinates_and_active_city() -> None:
    invalid = cast(GeoPoint, (Decimal("0"), Decimal("0")))
    with pytest.raises(LocationValidationError):
        ListingLocation(CITY_ID, invalid)
    with pytest.raises(LocationValidationError):
        validate_listing_location(CITY, invalid)
    with pytest.raises(InactiveCityError):
        validate_listing_location(cast(CityCatalogEntry, None))
    with pytest.raises(InactiveCityError):
        validate_listing_location(replace(CITY, status=CityStatus.RETIRED), ORIGIN)


def test_money_and_location_core_imports_only_stdlib_or_its_own_packages() -> None:
    source = Path(__file__).resolve().parents[2] / "src"
    core_packages = (
        "marketplace.listings.domain",
        "marketplace.discovery.domain",
        "marketplace.discovery.application",
    )
    for package in core_packages:
        files = tuple(source.joinpath(*package.split(".")).rglob("*.py"))
        assert files, package
        for path in files:
            # The Listings guard covers draft-specific dependencies.
            if package == "marketplace.listings.domain" and path.name != "money.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    imports = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    assert node.level == 0, path
                    imports = [node.module or ""]
                else:
                    continue
                for module in imports:
                    # SRC-04 uses the shared IDN-08 and SAF-02 core interfaces.
                    if (
                        path == source / "marketplace/discovery/application/search.py"
                        and module
                        in {
                            "marketplace.identity.application.authorization",
                            "marketplace.identity.application.ports",
                            "marketplace.identity.application.rate_limits",
                            "marketplace.identity.domain.legal",
                            "marketplace.identity.domain.rate_limits",
                            "marketplace.identity.domain.values",
                        }
                    ):
                        continue
                    assert module.split(".")[0] in stdlib_module_names or any(
                        module == allowed or module.startswith(f"{allowed}.")
                        for allowed in core_packages
                    ), (path, module)
