"""Tests for pure search radius validation and existing SearchDraft contracts."""

from decimal import Decimal
from typing import cast

import pytest

from telegram_gateway.discovery.domain.criteria import (
    RADII_KM,
    SearchDraft,
    SearchSort,
)

USER_ID = 100_001
LAT = Decimal("10.123456")
LON = Decimal("20.654321")
SENTINEL_LAT = Decimal("41.987654")
SENTINEL_LON = Decimal("-73.456789")


def _call_validate_coordinate_pair(
    latitude: object, longitude: object
) -> tuple[Decimal, Decimal] | None:
    from telegram_gateway.bot.search_radius_input import validate_coordinate_pair

    return validate_coordinate_pair(latitude, longitude)


@pytest.mark.parametrize("radius_km", [1, 3, 5, 10, 25, 50, 100])
def test_characterization_search_draft_accepts_all_seven_approved_presets(
    radius_km: int,
) -> None:
    assert RADII_KM == (1, 3, 5, 10, 25, 50, 100)
    draft = SearchDraft(
        telegram_user_id=USER_ID,
        latitude=LAT,
        longitude=LON,
        radius_km=radius_km,
        sort=SearchSort.DISTANCE_ASC,
    )
    assert draft.correction_hint() is None


@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [
        (Decimal("-90"), Decimal("-180")),
        (Decimal("90"), Decimal("180")),
        (Decimal("-90"), Decimal("180")),
        (Decimal("90"), Decimal("-180")),
        (Decimal("0"), Decimal("0")),
    ],
)
def test_characterization_search_draft_accepts_decimal_endpoints_and_zero(
    latitude: Decimal, longitude: Decimal
) -> None:
    draft = SearchDraft(
        telegram_user_id=USER_ID,
        latitude=latitude,
        longitude=longitude,
        radius_km=10,
    )
    assert draft.correction_hint() is None


@pytest.mark.parametrize(
    "radius_km",
    [0, 2, 7, 101, -5, True, False, 10.0, Decimal("10"), "10", None],
)
def test_characterization_search_draft_rejects_invalid_presets(
    radius_km: object,
) -> None:
    draft = SearchDraft(
        telegram_user_id=USER_ID,
        latitude=LAT,
        longitude=LON,
        radius_km=cast(int | None, radius_km),
    )
    assert draft.correction_hint() is not None


@pytest.mark.parametrize(
    ("latitude", "longitude", "radius_km", "sort"),
    [
        (None, LON, 10, SearchSort.NEWEST),
        (LAT, None, 10, SearchSort.NEWEST),
        (LAT, LON, None, SearchSort.NEWEST),
        (None, None, 10, SearchSort.NEWEST),
        (None, None, None, SearchSort.DISTANCE_ASC),
        (Decimal("90.000001"), Decimal("0"), 10, SearchSort.NEWEST),
        (Decimal("-90.000001"), Decimal("0"), 10, SearchSort.NEWEST),
        (Decimal("0"), Decimal("180.000001"), 10, SearchSort.NEWEST),
        (Decimal("0"), Decimal("-180.000001"), 10, SearchSort.NEWEST),
        (Decimal("10.1234567"), Decimal("20"), 10, SearchSort.NEWEST),
        (Decimal("10"), Decimal("20.1234567"), 10, SearchSort.NEWEST),
        (Decimal("1.0000000"), Decimal("0"), 10, SearchSort.NEWEST),
        (Decimal("0"), Decimal("0.0000000"), 10, SearchSort.NEWEST),
        (10.5, Decimal("20"), 10, SearchSort.NEWEST),
        (Decimal("10"), 20.5, 10, SearchSort.NEWEST),
        (10, Decimal("20"), 10, SearchSort.NEWEST),
        (Decimal("10"), 20, 10, SearchSort.NEWEST),
        (True, Decimal("20"), 10, SearchSort.NEWEST),
        (Decimal("10"), False, 10, SearchSort.NEWEST),
        ("10.5", Decimal("20"), 10, SearchSort.NEWEST),
        (Decimal("10"), "20.5", 10, SearchSort.NEWEST),
        (Decimal("NaN"), Decimal("0"), 10, SearchSort.NEWEST),
        (Decimal("0"), Decimal("NaN"), 10, SearchSort.NEWEST),
        (Decimal("sNaN"), Decimal("0"), 10, SearchSort.NEWEST),
        (Decimal("0"), Decimal("sNaN"), 10, SearchSort.NEWEST),
        (Decimal("Infinity"), Decimal("0"), 10, SearchSort.NEWEST),
        (Decimal("0"), Decimal("-Infinity"), 10, SearchSort.NEWEST),
    ],
)
def test_characterization_search_draft_rejects_invalid_coords_and_distance_sort(
    latitude: object,
    longitude: object,
    radius_km: int | None,
    sort: SearchSort,
) -> None:
    draft = SearchDraft(
        telegram_user_id=USER_ID,
        latitude=cast(Decimal | None, latitude),
        longitude=cast(Decimal | None, longitude),
        radius_km=radius_km,
        sort=sort,
    )
    assert draft.correction_hint() is not None


def test_characterization_search_draft_preserves_signed_zero() -> None:
    neg_lat = Decimal("-0.0")
    neg_lon = Decimal("-0.000000")
    draft = SearchDraft(
        telegram_user_id=USER_ID,
        latitude=neg_lat,
        longitude=neg_lon,
        radius_km=10,
    )
    assert draft.correction_hint() is None
    assert draft.latitude is not None and draft.longitude is not None
    assert draft.latitude.is_signed() is True
    assert format(draft.latitude, "f") == "-0.0"
    assert draft.longitude.is_signed() is True
    assert format(draft.longitude, "f") == "-0.000000"


def test_characterization_search_draft_repr_hides_secrecy_sentinels() -> None:
    draft = SearchDraft(
        telegram_user_id=USER_ID,
        latitude=SENTINEL_LAT,
        longitude=SENTINEL_LON,
        radius_km=25,
    )
    assert draft.correction_hint() is None
    rendered = repr(draft)
    assert "41.987654" not in rendered
    assert "-73.456789" not in rendered


@pytest.mark.parametrize(
    ("latitude", "longitude", "expected_lat_repr", "expected_lon_repr"),
    [
        (Decimal("10.123456"), Decimal("20.654321"), "10.123456", "20.654321"),
        (Decimal("-45.5"), Decimal("90.25"), "-45.5", "90.25"),
        (Decimal("-90"), Decimal("-180"), "-90", "-180"),
        (Decimal("90"), Decimal("180"), "90", "180"),
        (Decimal("-90"), Decimal("180"), "-90", "180"),
        (Decimal("90"), Decimal("-180"), "90", "-180"),
        (Decimal("0"), Decimal("0"), "0", "0"),
        (Decimal("10.50"), Decimal("-20.1000"), "10.50", "-20.1000"),
        (Decimal("0"), Decimal("10.50"), "0", "10.50"),
        (Decimal("-20.1000"), Decimal("0"), "-20.1000", "0"),
    ],
)
def test_validate_coordinate_pair_accepts_valid_decimals_and_retains_scale(
    latitude: Decimal,
    longitude: Decimal,
    expected_lat_repr: str,
    expected_lon_repr: str,
) -> None:
    result = _call_validate_coordinate_pair(latitude, longitude)
    assert result is not None
    out_lat, out_lon = result
    assert type(out_lat) is Decimal and type(out_lon) is Decimal
    assert format(out_lat, "f") == expected_lat_repr
    assert format(out_lon, "f") == expected_lon_repr
    assert out_lat.is_signed() is expected_lat_repr.startswith("-")
    assert out_lon.is_signed() is expected_lon_repr.startswith("-")


@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [
        (10, Decimal("20")),
        (Decimal("10"), 20),
        (10.5, Decimal("20")),
        (Decimal("10"), 20.5),
        (True, Decimal("20")),
        (Decimal("10"), False),
        ("10.5", Decimal("20")),
        (Decimal("10"), "20.5"),
        (None, Decimal("20")),
        (Decimal("10"), None),
        (Decimal("NaN"), Decimal("0")),
        (Decimal("0"), Decimal("NaN")),
        (Decimal("sNaN"), Decimal("0")),
        (Decimal("0"), Decimal("sNaN")),
        (Decimal("Infinity"), Decimal("0")),
        (Decimal("-Infinity"), Decimal("0")),
        (Decimal("0"), Decimal("Infinity")),
        (Decimal("0"), Decimal("-Infinity")),
        (Decimal("90.000001"), Decimal("0")),
        (Decimal("-90.000001"), Decimal("0")),
        (Decimal("0"), Decimal("180.000001")),
        (Decimal("0"), Decimal("-180.000001")),
        (Decimal("10.1234567"), Decimal("20")),
        (Decimal("10"), Decimal("20.1234567")),
        (Decimal("1.0000000"), Decimal("0")),
        (Decimal("0"), Decimal("1.0000000")),
        (Decimal("0.0000000"), Decimal("0")),
        (Decimal("0"), Decimal("0.0000000")),
        (Decimal("-0.0000000"), Decimal("0")),
    ],
)
def test_validate_coordinate_pair_rejects_invalid_inputs(
    latitude: object, longitude: object
) -> None:
    assert _call_validate_coordinate_pair(latitude, longitude) is None


@pytest.mark.parametrize(
    ("latitude", "longitude", "expected_lat_repr", "expected_lon_repr"),
    [
        (Decimal("-0.0"), Decimal("10.50"), "0", "10.50"),
        (Decimal("-20.1000"), Decimal("-0.000000"), "-20.1000", "0"),
        (Decimal("-0.0"), Decimal("-0.000000"), "0", "0"),
    ],
)
def test_validate_coordinate_pair_canonicalizes_signed_zero_sign_and_repr(
    latitude: Decimal,
    longitude: Decimal,
    expected_lat_repr: str,
    expected_lon_repr: str,
) -> None:
    if latitude.is_zero():
        assert latitude.is_signed() is True
    if longitude.is_zero():
        assert longitude.is_signed() is True
    assert latitude.is_zero() or longitude.is_zero()
    result = _call_validate_coordinate_pair(latitude, longitude)
    assert result is not None
    out_lat, out_lon = result
    assert type(out_lat) is Decimal and type(out_lon) is Decimal
    assert format(out_lat, "f") == expected_lat_repr
    assert format(out_lon, "f") == expected_lon_repr
    assert out_lat.is_signed() is expected_lat_repr.startswith("-")
    assert out_lon.is_signed() is expected_lon_repr.startswith("-")


@pytest.mark.parametrize(
    ("latitude", "longitude", "expected_lat_repr", "expected_lon_repr"),
    [
        (Decimal("0.0"), Decimal("10.50"), "0", "10.50"),
        (Decimal("-20.1000"), Decimal("0.000000"), "-20.1000", "0"),
        (Decimal("0.00"), Decimal("0.000000"), "0", "0"),
    ],
)
def test_validate_coordinate_pair_canonicalizes_scaled_unsigned_zero(
    latitude: Decimal,
    longitude: Decimal,
    expected_lat_repr: str,
    expected_lon_repr: str,
) -> None:
    if latitude.is_zero():
        assert not latitude.is_signed() and format(latitude, "f") != "0"
    if longitude.is_zero():
        assert not longitude.is_signed() and format(longitude, "f") != "0"
    assert latitude.is_zero() or longitude.is_zero()
    result = _call_validate_coordinate_pair(latitude, longitude)
    assert result is not None
    out_lat, out_lon = result
    assert type(out_lat) is Decimal and type(out_lon) is Decimal
    assert format(out_lat, "f") == expected_lat_repr
    assert format(out_lon, "f") == expected_lon_repr
    assert out_lat.is_signed() is expected_lat_repr.startswith("-")
    assert out_lon.is_signed() is expected_lon_repr.startswith("-")


def _call_parse_search_center(
    source: object, *, venue: object = None
) -> tuple[Decimal, Decimal] | None:
    from telegram_gateway.bot.search_radius_input import parse_search_center

    return parse_search_center(source, venue=venue)


@pytest.mark.parametrize(
    ("pair", "expected_lat_repr", "expected_lon_repr"),
    [
        ((Decimal("10.123456"), Decimal("20.654321")), "10.123456", "20.654321"),
        ((Decimal("-90"), Decimal("180")), "-90", "180"),
        ((Decimal("-0.0"), Decimal("10.50")), "0", "10.50"),
        ((Decimal("-20.1000"), Decimal("0.000000")), "-20.1000", "0"),
    ],
)
def test_parse_search_center_accepts_typed_decimal_pairs(
    pair: tuple[Decimal, Decimal],
    expected_lat_repr: str,
    expected_lon_repr: str,
) -> None:
    result = _call_parse_search_center(pair)
    assert result is not None
    out_lat, out_lon = result
    assert type(out_lat) is Decimal and type(out_lon) is Decimal
    assert format(out_lat, "f") == expected_lat_repr
    assert format(out_lon, "f") == expected_lon_repr
    assert out_lat.is_signed() is expected_lat_repr.startswith("-")
    assert out_lon.is_signed() is expected_lon_repr.startswith("-")


@pytest.mark.parametrize(
    ("source", "venue"),
    [
        ((LAT, LON), object()),
        ("10.123456, 20.654321", object()),
        ((LAT,), None),
        ((LAT, LON, Decimal("1")), None),
        ([LAT, LON], None),
        ((10.5, LON), None),
        ((Decimal("90.000001"), Decimal("0")), None),
        (None, None),
        (123, None),
        (True, None),
    ],
)
def test_parse_search_center_rejects_venue_and_invalid_typed_sources(
    source: object, venue: object
) -> None:
    assert _call_parse_search_center(source, venue=venue) is None


@pytest.mark.parametrize(
    ("raw", "expected_lat_repr", "expected_lon_repr"),
    [
        ("10.123456, 20.654321", "10.123456", "20.654321"),
        ("10.5 -20.25", "10.5", "-20.25"),
        ("+10.50, -20.1000", "10.50", "-20.1000"),
        ("0, 0", "0", "0"),
        ("-0.0, -0.000000", "0", "0"),
        ("0.0, 10.50", "0", "10.50"),
        ("-20.1000, -0.000000", "-20.1000", "0"),
        ("-90, -180", "-90", "-180"),
        ("90, 180", "90", "180"),
        ("  12.34 ,  -56.78  ", "12.34", "-56.78"),
        (" " * 60 + "1, 2", "1", "2"),
    ],
)
def test_parse_search_center_accepts_valid_decimal_text_and_64_char_boundary(
    raw: str,
    expected_lat_repr: str,
    expected_lon_repr: str,
) -> None:
    if raw.startswith(" " * 60):
        assert len(raw) == 64
    result = _call_parse_search_center(raw)
    assert result is not None
    out_lat, out_lon = result
    assert type(out_lat) is Decimal and type(out_lon) is Decimal
    assert format(out_lat, "f") == expected_lat_repr
    assert format(out_lon, "f") == expected_lon_repr
    assert out_lat.is_signed() is expected_lat_repr.startswith("-")
    assert out_lon.is_signed() is expected_lon_repr.startswith("-")


def test_parse_search_center_rejects_65_char_text_overflow() -> None:
    raw = " " * 61 + "1, 2"
    assert len(raw) == 65
    assert _call_parse_search_center(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "10.5\n20.5",
        "10.5\r20.5",
        "10.5\t20.5",
        "10.5, 20.5\n",
        "\x0010.5, 20.5",
        "10.5\u00a020.5",
        "10.5\u202820.5",
        "10.5\u202920.5",
        "10.5, 20.5\ud800",
        "10.5",
        "10.5,",
        ", 20.5",
        "10, 20, 30",
        "10,,20",
        "10, 20,",
        "10; 20",
        "10,5 20,5",
        "10.5, 20,5",
        "lat 10.5, 20.5",
        "10.5, 20.5 km",
        ".5, 20",
        "10., 20",
        "1e1, 20",
        "10, 2E1",
        "NaN, 0",
        "0, NaN",
        "Infinity, 0",
        "0, -Infinity",
        "10.1234567, 20",
        "10, 20.1234567",
        "10.1234560, 20",
        "10, 20.1234560",
        "1.0000000, 0",
        "0, 0.0000000",
        "-0.0000000, 0",
        "90.000001, 0",
        "-90.000001, 0",
        "0, 180.000001",
        "0, -180.000001",
        "91, 0",
        "0, 181",
    ],
)
def test_parse_search_center_rejects_invalid_decimal_text(raw: str) -> None:
    assert _call_parse_search_center(raw) is None


@pytest.mark.parametrize(
    (
        "latitude",
        "longitude",
        "expected_lat_sign",
        "expected_lon_sign",
        "expected_lat_repr",
        "expected_lon_repr",
    ),
    [
        (10.123456, -20.654321, 1.0, -1.0, "10.123456", "-20.654321"),
        (-45.5, 90.25, -1.0, 1.0, "-45.5", "90.25"),
        (-90.0, -180.0, -1.0, -1.0, "-90.0", "-180.0"),
        (90.0, 180.0, 1.0, 1.0, "90.0", "180.0"),
        (-90.0, 180.0, -1.0, 1.0, "-90.0", "180.0"),
        (90.0, -180.0, 1.0, -1.0, "90.0", "-180.0"),
        (0.0, 0.0, 1.0, 1.0, "0", "0"),
        (-0.0, -0.0, -1.0, -1.0, "0", "0"),
        (-0.0, 10.5, -1.0, 1.0, "0", "10.5"),
        (-20.25, -0.0, -1.0, -1.0, "-20.25", "0"),
    ],
)
def test_parse_search_center_accepts_ordinary_static_telegram_location(
    latitude: float,
    longitude: float,
    expected_lat_sign: float,
    expected_lon_sign: float,
    expected_lat_repr: str,
    expected_lon_repr: str,
) -> None:
    from math import copysign

    from aiogram.types import Location

    loc = Location(latitude=latitude, longitude=longitude)
    assert type(loc.latitude) is float and type(loc.longitude) is float
    assert copysign(1.0, loc.latitude) == expected_lat_sign
    assert copysign(1.0, loc.longitude) == expected_lon_sign
    result = _call_parse_search_center(loc)
    assert result is not None
    out_lat, out_lon = result
    assert type(out_lat) is Decimal and type(out_lon) is Decimal
    assert format(out_lat, "f") == expected_lat_repr
    assert format(out_lon, "f") == expected_lon_repr
    assert out_lat.is_signed() is expected_lat_repr.startswith("-")
    assert out_lon.is_signed() is expected_lon_repr.startswith("-")


@pytest.mark.parametrize(
    ("latitude", "longitude", "expected_lat_repr", "expected_lon_repr"),
    [
        (-90, 180, "-90", "180"),
        (0, 0, "0", "0"),
    ],
)
def test_parse_search_center_accepts_constructed_int_location_endpoints(
    latitude: int,
    longitude: int,
    expected_lat_repr: str,
    expected_lon_repr: str,
) -> None:
    from aiogram.types import Location

    loc = Location.model_construct(latitude=latitude, longitude=longitude)
    assert type(loc.latitude) is int and type(loc.longitude) is int
    result = _call_parse_search_center(loc)
    assert result is not None
    out_lat, out_lon = result
    assert type(out_lat) is Decimal and type(out_lon) is Decimal
    assert format(out_lat, "f") == expected_lat_repr
    assert format(out_lon, "f") == expected_lon_repr
    assert out_lat.is_signed() is expected_lat_repr.startswith("-")
    assert out_lon.is_signed() is expected_lon_repr.startswith("-")


@pytest.mark.parametrize(
    ("latitude", "longitude", "live_period", "venue"),
    [
        (10.0, 20.0, 60, None),
        (10.0, 20.0, 0, None),
        (10.123456, 20.654321, None, object()),
        (10.1234567, 20.0, None, None),
        (10.0, 20.1234567, None, None),
        (0.0000001, 0.0, None, None),
        (0.0, -0.0000001, None, None),
        (90.000001, 0.0, None, None),
        (-90.000001, 0.0, None, None),
        (0.0, 180.000001, None, None),
        (0.0, -180.000001, None, None),
    ],
)
def test_parse_search_center_rejects_ordinary_decoded_invalid_locations(
    latitude: float,
    longitude: float,
    live_period: int | None,
    venue: object,
) -> None:
    from aiogram.types import Location

    loc = Location(latitude=latitude, longitude=longitude, live_period=live_period)
    assert loc.live_period == live_period
    assert _call_parse_search_center(loc, venue=venue) is None


@pytest.mark.parametrize(
    ("attrs", "check_attr", "expected_type"),
    [
        ({}, None, None),
        ({"longitude": 20.0}, "latitude", None),
        ({"latitude": 10.0}, "longitude", None),
        ({"latitude": None, "longitude": 20.0}, "latitude", type(None)),
        ({"latitude": 10.0, "longitude": None}, "longitude", type(None)),
        ({"latitude": True, "longitude": 20.0}, "latitude", bool),
        ({"latitude": 10.0, "longitude": False}, "longitude", bool),
        ({"latitude": "10.5", "longitude": 20.0}, "latitude", str),
        ({"latitude": 10.0, "longitude": "20.5"}, "longitude", str),
        ({"latitude": Decimal("10.5"), "longitude": 20.0}, "latitude", Decimal),
        ({"latitude": 10**400, "longitude": 0}, "latitude", int),
        ({"latitude": -(10**400), "longitude": 0}, "latitude", int),
        ({"latitude": 0, "longitude": 10**400}, "longitude", int),
        ({"latitude": 0, "longitude": -(10**400)}, "longitude", int),
        ({"latitude": 91, "longitude": 0}, "latitude", int),
        ({"latitude": 0, "longitude": -181}, "longitude", int),
        ({"latitude": float("nan"), "longitude": 0.0}, "latitude", float),
        ({"latitude": 0.0, "longitude": float("nan")}, "longitude", float),
        ({"latitude": float("inf"), "longitude": 0.0}, "latitude", float),
        ({"latitude": float("-inf"), "longitude": 0.0}, "latitude", float),
        ({"latitude": 0.0, "longitude": float("inf")}, "longitude", float),
        ({"latitude": 0.0, "longitude": float("-inf")}, "longitude", float),
        ({"latitude": 10.0, "longitude": 20.0, "live_period": 0}, "live_period", int),
    ],
)
def test_parse_search_center_rejects_constructed_malformed_locations(
    attrs: dict[str, object],
    check_attr: str | None,
    expected_type: type[object] | None,
) -> None:
    from math import isnan

    from aiogram.types import Location

    loc = Location.model_construct(_fields_set=None, **attrs)
    if check_attr is None:
        assert not hasattr(loc, "latitude") and not hasattr(loc, "longitude")
    elif expected_type is None:
        assert not hasattr(loc, check_attr)
    else:
        val = getattr(loc, check_attr)
        assert type(val) is expected_type
        raw = attrs[check_attr]
        if type(raw) is float and isnan(raw):
            assert isnan(val)
        else:
            assert val == raw
    assert _call_parse_search_center(loc) is None


def test_parse_search_center_rejects_duck_typed_namespace_location() -> None:
    from types import SimpleNamespace

    fake_loc = SimpleNamespace(latitude=10.0, longitude=20.0, live_period=None)
    assert _call_parse_search_center(fake_loc) is None


def _call_apply_radius_to_draft(
    draft: object, latitude: object, longitude: object, radius_km: object
) -> tuple[SearchDraft, bool] | None:
    from telegram_gateway.bot.search_radius_input import apply_radius_to_draft

    return apply_radius_to_draft(
        cast(SearchDraft, draft), latitude, longitude, radius_km
    )


def _rich_valid_draft(
    *,
    latitude: Decimal | None = None,
    longitude: Decimal | None = None,
    radius_km: int | None = None,
    sort: SearchSort = SearchSort.PRICE_ASC,
) -> SearchDraft:
    from uuid import UUID

    from telegram_gateway.listings.draft_values import (
        GatewayCurrency,
        GatewayRentalPeriodUnit,
    )

    draft = SearchDraft(
        telegram_user_id=USER_ID,
        keyword="дрель",
        city_id=UUID("11111111-1111-4111-8111-111111111111"),
        latitude=latitude,
        longitude=longitude,
        radius_km=radius_km,
        currency=GatewayCurrency.RUB,
        period_unit=GatewayRentalPeriodUnit.DAY,
        min_price=Decimal("0.00"),
        max_price=Decimal("500.00"),
        sort=sort,
        limit=10,
    )
    assert draft.correction_hint() is None
    return draft


@pytest.mark.parametrize("radius_km", [1, 3, 5, 10, 25, 50, 100])
def test_apply_radius_to_draft_accepts_all_seven_presets_and_preserves_criteria(
    radius_km: int,
) -> None:
    original = _rich_valid_draft()
    result = _call_apply_radius_to_draft(original, LAT, LON, radius_km)
    assert result is not None
    candidate, changed = result
    assert changed is True
    assert candidate is not original
    assert candidate.correction_hint() is None
    assert candidate.latitude == LAT
    assert candidate.longitude == LON
    assert candidate.radius_km == radius_km
    assert candidate.telegram_user_id == original.telegram_user_id
    assert candidate.keyword == original.keyword
    assert candidate.city_id == original.city_id
    assert candidate.currency is original.currency
    assert candidate.period_unit is original.period_unit
    assert candidate.min_price == original.min_price
    assert candidate.max_price == original.max_price
    assert candidate.sort is original.sort
    assert candidate.limit == original.limit
    assert original.latitude is None
    assert original.longitude is None
    assert original.radius_km is None


@pytest.mark.parametrize(
    ("new_lat", "new_lon", "new_radius", "expected_changed"),
    [
        (Decimal("11.0"), Decimal("20.00"), 10, True),
        (Decimal("10.0"), Decimal("20.00"), 25, True),
        (Decimal("10.0"), Decimal("20.00"), 10, False),
        (Decimal("10"), Decimal("20.0"), 10, False),
    ],
)
def test_apply_radius_to_draft_detects_center_radius_and_cross_scale_changes(
    new_lat: Decimal,
    new_lon: Decimal,
    new_radius: int,
    expected_changed: bool,
) -> None:
    original = _rich_valid_draft(
        latitude=Decimal("10.0"), longitude=Decimal("20.00"), radius_km=10
    )
    result = _call_apply_radius_to_draft(original, new_lat, new_lon, new_radius)
    assert result is not None
    candidate, changed = result
    assert changed is expected_changed
    assert candidate.correction_hint() is None
    assert candidate.latitude == new_lat
    assert candidate.longitude == new_lon
    assert candidate.radius_km == new_radius
    assert original.latitude == Decimal("10.0")
    assert original.longitude == Decimal("20.00")
    assert original.radius_km == 10


def test_apply_radius_to_draft_canonicalizes_zero_and_hides_sentinels() -> None:
    original = _rich_valid_draft()
    zero_result = _call_apply_radius_to_draft(
        original, Decimal("-0.0"), Decimal("-0.000000"), 10
    )
    assert zero_result is not None
    zero_candidate, zero_changed = zero_result
    assert zero_changed is True
    assert zero_candidate.latitude is not None
    assert zero_candidate.longitude is not None
    assert not zero_candidate.latitude.is_signed()
    assert not zero_candidate.longitude.is_signed()
    assert format(zero_candidate.latitude, "f") == "0"
    assert format(zero_candidate.longitude, "f") == "0"

    sentinel_result = _call_apply_radius_to_draft(
        original, SENTINEL_LAT, SENTINEL_LON, 25
    )
    assert sentinel_result is not None
    sentinel_candidate, sentinel_changed = sentinel_result
    assert sentinel_changed is True
    assert sentinel_candidate.correction_hint() is None
    rendered = repr(sentinel_candidate)
    assert "41.987654" not in rendered
    assert "-73.456789" not in rendered


@pytest.mark.parametrize(
    ("draft_override", "latitude", "longitude", "radius_km"),
    [
        (None, LAT, LON, 10),
        ({}, LAT, LON, 10),
        ("VALID", LAT, LON, 0),
        ("VALID", LAT, LON, 2),
        ("VALID", LAT, LON, 7),
        ("VALID", LAT, LON, 101),
        ("VALID", LAT, LON, -5),
        ("VALID", LAT, LON, True),
        ("VALID", LAT, LON, False),
        ("VALID", LAT, LON, 10.0),
        ("VALID", LAT, LON, Decimal("10")),
        ("VALID", LAT, LON, "10"),
        ("VALID", LAT, LON, None),
        ("VALID", Decimal("90.000001"), Decimal("0"), 10),
        ("VALID", Decimal("0"), Decimal("-180.000001"), 10),
        ("VALID", Decimal("1.0000000"), Decimal("0"), 10),
        ("VALID", 10.5, Decimal("20"), 10),
        ("VALID", Decimal("NaN"), Decimal("0"), 10),
        ("VALID", None, LON, 10),
        ("VALID", True, LON, 10),
    ],
)
def test_apply_radius_to_draft_rejects_invalid_replacements_and_non_draft(
    draft_override: object,
    latitude: object,
    longitude: object,
    radius_km: object,
) -> None:
    target = _rich_valid_draft() if draft_override == "VALID" else draft_override
    assert _call_apply_radius_to_draft(target, latitude, longitude, radius_km) is None


@pytest.mark.parametrize(
    "invalid_original",
    [
        SearchDraft(telegram_user_id=USER_ID, keyword=""),
        SearchDraft(telegram_user_id=USER_ID, limit=21),
        SearchDraft(
            telegram_user_id=USER_ID,
            min_price=Decimal("500.00"),
            max_price=Decimal("100.00"),
        ),
    ],
)
def test_apply_radius_to_draft_rejects_invalid_unrelated_original_fields(
    invalid_original: SearchDraft,
) -> None:
    assert invalid_original.correction_hint() is not None
    assert _call_apply_radius_to_draft(invalid_original, LAT, LON, 10) is None


@pytest.mark.parametrize(
    ("orig_lat", "orig_lon", "orig_radius", "orig_sort"),
    [
        (None, None, None, SearchSort.DISTANCE_ASC),
        (LAT, LON, 2, SearchSort.NEWEST),
        (LAT, None, 10, SearchSort.NEWEST),
        (None, LON, 10, SearchSort.NEWEST),
        (LAT, LON, None, SearchSort.NEWEST),
        (Decimal("1.0000000"), Decimal("0"), 10, SearchSort.NEWEST),
        (Decimal("91"), Decimal("0"), 10, SearchSort.NEWEST),
    ],
)
def test_apply_radius_to_draft_rejects_invalid_original_geo_without_repair(
    orig_lat: Decimal | None,
    orig_lon: Decimal | None,
    orig_radius: int | None,
    orig_sort: SearchSort,
) -> None:
    from dataclasses import replace

    original = SearchDraft(
        telegram_user_id=USER_ID,
        latitude=orig_lat,
        longitude=orig_lon,
        radius_km=orig_radius,
        sort=orig_sort,
    )
    snapshot = (
        original.latitude,
        original.longitude,
        original.radius_km,
        original.sort,
    )
    assert original.correction_hint() is not None
    assert (
        replace(original, latitude=LAT, longitude=LON, radius_km=10).correction_hint()
        is None
    )
    assert _call_apply_radius_to_draft(original, LAT, LON, 10) is None
    assert (
        original.latitude,
        original.longitude,
        original.radius_km,
        original.sort,
    ) == snapshot


def _call_clear_radius_from_draft(draft: object) -> tuple[SearchDraft, bool] | None:
    from telegram_gateway.bot.search_radius_input import clear_radius_from_draft

    return clear_radius_from_draft(cast(SearchDraft, draft))


def test_clear_radius_clears_newest_without_price_and_hides_sentinels() -> None:
    from uuid import UUID

    original = SearchDraft(
        telegram_user_id=USER_ID,
        keyword="дрель",
        city_id=UUID("11111111-1111-4111-8111-111111111111"),
        latitude=SENTINEL_LAT,
        longitude=SENTINEL_LON,
        radius_km=10,
        sort=SearchSort.NEWEST,
        limit=8,
    )
    assert original.correction_hint() is None
    rendered = repr(original)
    assert "41.987654" not in rendered
    assert "-73.456789" not in rendered

    result = _call_clear_radius_from_draft(original)
    assert result is not None
    candidate, sort_reset = result
    assert sort_reset is False
    assert candidate is not original
    assert candidate.correction_hint() is None
    assert candidate.latitude is None
    assert candidate.longitude is None
    assert candidate.radius_km is None
    assert candidate.currency is None
    assert candidate.period_unit is None
    assert candidate.sort is SearchSort.NEWEST
    assert candidate.telegram_user_id == original.telegram_user_id
    assert candidate.keyword == original.keyword
    assert candidate.city_id == original.city_id
    assert candidate.limit == original.limit
    assert original.latitude == SENTINEL_LAT
    assert original.longitude == SENTINEL_LON
    assert original.radius_km == 10


@pytest.mark.parametrize("sort", [SearchSort.PRICE_ASC, SearchSort.PRICE_DESC])
def test_clear_radius_preserves_price_sorts_and_unrelated_criteria(
    sort: SearchSort,
) -> None:
    original = _rich_valid_draft(latitude=LAT, longitude=LON, radius_km=25, sort=sort)
    result = _call_clear_radius_from_draft(original)
    assert result is not None
    candidate, sort_reset = result
    assert sort_reset is False
    assert candidate is not original
    assert candidate.correction_hint() is None
    assert candidate.latitude is None
    assert candidate.longitude is None
    assert candidate.radius_km is None
    assert candidate.sort is sort
    assert candidate.keyword == original.keyword
    assert candidate.city_id == original.city_id
    assert candidate.currency is original.currency
    assert candidate.period_unit is original.period_unit
    assert candidate.min_price == original.min_price
    assert candidate.max_price == original.max_price
    assert candidate.limit == original.limit
    assert original.latitude == LAT
    assert original.longitude == LON
    assert original.radius_km == 25
    assert _call_clear_radius_from_draft(candidate) is None


@pytest.mark.parametrize(
    "target",
    [
        None,
        {},
        SearchDraft(telegram_user_id=USER_ID),
        SearchDraft(telegram_user_id=USER_ID, keyword="дрель"),
        SearchDraft(telegram_user_id=USER_ID, sort=SearchSort.DISTANCE_ASC),
        SearchDraft(
            telegram_user_id=USER_ID, latitude=LAT, longitude=None, radius_km=10
        ),
        SearchDraft(
            telegram_user_id=USER_ID, latitude=None, longitude=LON, radius_km=10
        ),
        SearchDraft(
            telegram_user_id=USER_ID, latitude=LAT, longitude=LON, radius_km=None
        ),
        SearchDraft(
            telegram_user_id=USER_ID, latitude=None, longitude=None, radius_km=10
        ),
        SearchDraft(
            telegram_user_id=USER_ID,
            latitude=LAT,
            longitude=LON,
            radius_km=10,
            keyword="",
        ),
        SearchDraft(
            telegram_user_id=USER_ID,
            latitude=LAT,
            longitude=LON,
            radius_km=10,
            limit=21,
        ),
        SearchDraft(
            telegram_user_id=USER_ID,
            latitude=LAT,
            longitude=LON,
            radius_km=10,
            min_price=Decimal("500.00"),
            max_price=Decimal("100.00"),
        ),
    ],
)
def test_clear_radius_rejects_absent_partial_wrong_type_and_unrelated_invalid(
    target: object,
) -> None:
    assert _call_clear_radius_from_draft(target) is None


def test_clear_radius_resets_distance_sort_independently_of_price() -> None:
    from dataclasses import replace
    from uuid import UUID

    original = SearchDraft(
        telegram_user_id=USER_ID,
        keyword="дрель",
        city_id=UUID("11111111-1111-4111-8111-111111111111"),
        latitude=SENTINEL_LAT,
        longitude=SENTINEL_LON,
        radius_km=10,
        sort=SearchSort.DISTANCE_ASC,
        limit=8,
    )
    assert original.correction_hint() is None
    rendered = repr(original)
    assert "41.987654" not in rendered
    assert "-73.456789" not in rendered
    assert (
        replace(
            original, latitude=None, longitude=None, radius_km=None
        ).correction_hint()
        is not None
    )

    result = _call_clear_radius_from_draft(original)
    assert result is not None
    candidate, sort_reset = result
    assert sort_reset is True
    assert candidate is not original
    assert candidate.correction_hint() is None
    assert candidate.sort is SearchSort.NEWEST
    assert candidate.latitude is None
    assert candidate.longitude is None
    assert candidate.radius_km is None
    assert candidate.currency is None
    assert candidate.period_unit is None
    assert candidate.telegram_user_id == original.telegram_user_id
    assert candidate.keyword == original.keyword
    assert candidate.city_id == original.city_id
    assert candidate.limit == original.limit
    assert original.sort is SearchSort.DISTANCE_ASC
    assert original.latitude == SENTINEL_LAT
    assert original.longitude == SENTINEL_LON
    assert original.radius_km == 10


@pytest.mark.parametrize(
    ("orig_lat", "orig_lon", "orig_radius"),
    [
        (LAT, LON, 2),
        (Decimal("1.0000000"), Decimal("0"), 10),
        (Decimal("0"), Decimal("0.0000000"), 10),
        (Decimal("91"), Decimal("0"), 10),
        (Decimal("0"), Decimal("-181"), 10),
    ],
)
def test_clear_radius_rejects_corrupted_full_triple_without_repair(
    orig_lat: Decimal,
    orig_lon: Decimal,
    orig_radius: int,
) -> None:
    from dataclasses import replace

    original = SearchDraft(
        telegram_user_id=USER_ID,
        latitude=orig_lat,
        longitude=orig_lon,
        radius_km=orig_radius,
        sort=SearchSort.NEWEST,
    )
    assert (
        original.latitude is not None
        and original.longitude is not None
        and original.radius_km is not None
    )
    snapshot = (
        original.latitude,
        original.longitude,
        original.radius_km,
        original.sort,
    )
    assert original.correction_hint() is not None
    assert (
        replace(
            original, latitude=None, longitude=None, radius_km=None
        ).correction_hint()
        is None
    )
    assert _call_clear_radius_from_draft(original) is None
    assert (
        original.latitude,
        original.longitude,
        original.radius_km,
        original.sort,
    ) == snapshot
