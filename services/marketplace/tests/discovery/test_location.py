import ast
from collections.abc import Mapping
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


_CORE_PACKAGES = (
    "marketplace.listings.domain",
    "marketplace.discovery.domain",
    "marketplace.discovery.application",
)
type _AllowedSymbolMap = Mapping[Path, Mapping[str, frozenset[str]]]


def _core_import_guard_config() -> tuple[
    Path, Path, dict[Path, set[str]], dict[Path, dict[str, frozenset[str]]]
]:
    source = Path(__file__).resolve().parents[2] / "src"
    saved_search_path = source / "marketplace/discovery/domain/saved_search.py"
    application = source / "marketplace/discovery/application"
    authorization = {
        "marketplace.identity.application.authorization",
        "marketplace.identity.application.ports",
        "marketplace.identity.domain.legal",
        "marketplace.identity.domain.values",
    }
    rate_limits = {
        "marketplace.identity.application.rate_limits",
        "marketplace.identity.domain.rate_limits",
    }
    identity_imports = {
        application / "detail.py": authorization | rate_limits,
        application / "search.py": authorization | rate_limits,
    }
    allowed_symbols: dict[Path, dict[str, frozenset[str]]] = {
        saved_search_path: {
            "marketplace.identity.domain.values": frozenset({"UserId"}),
        },
        application / "saved_search_criteria_edit.py": {
            "marketplace.identity.domain.values": frozenset({"UserId"}),
        },
        application / "saved_search_validation.py": {
            "marketplace.identity.domain.values": frozenset({"UserId"}),
            "marketplace.identity.domain.permissions": frozenset({"is_resource_owner"}),
        },
        application / "saved_search_ports.py": {
            "marketplace.identity.domain.legal": frozenset({"RequiredLegalVersions"}),
            "marketplace.identity.domain.values": frozenset({"UserId"}),
            "marketplace.identity.application.ports": frozenset(
                {"AuthorizationDeniedError", "IdentityLookup"}
            ),
        },
        application / "saved_search_boundary_checks.py": {
            "marketplace.identity.domain.values": frozenset(
                {"TelegramUserId", "TrustedTelegramIdentity", "UserId"}
            ),
            "marketplace.identity.domain.legal": frozenset(
                {
                    "PrivacyNoticeAcknowledgment",
                    "RequiredLegalVersions",
                    "TermsOfServiceAcceptance",
                }
            ),
            "marketplace.identity.domain.user": frozenset(
                {"RegisteredUser", "RegistrationState"}
            ),
        },
        application / "saved_search_reads.py": {
            "marketplace.identity.domain.values": frozenset(
                {"TrustedTelegramIdentity", "UserId"}
            ),
            "marketplace.identity.domain.permissions": frozenset({"is_resource_owner"}),
        },
        application / "saved_search_removal.py": {
            "marketplace.identity.application.ports": frozenset(
                {"UnregisteredUserError"}
            ),
            "marketplace.identity.domain.permissions": frozenset({"is_resource_owner"}),
            "marketplace.identity.domain.user": frozenset({"RegistrationState"}),
            "marketplace.identity.domain.values": frozenset(
                {"TrustedTelegramIdentity", "UserId"}
            ),
        },
        application / "saved_search_service.py": {
            "marketplace.identity.application.ports": frozenset(
                {"UnregisteredUserError"}
            ),
            "marketplace.identity.domain.legal": frozenset({"RequiredLegalVersions"}),
            "marketplace.identity.domain.user": frozenset({"RegistrationState"}),
            "marketplace.identity.domain.values": frozenset(
                {"TrustedTelegramIdentity", "UserId"}
            ),
        },
    }
    return source, saved_search_path, identity_imports, allowed_symbols


def _is_allowed_core_module(
    path: Path,
    module: str,
    *,
    saved_search_path: Path,
    identity_imports: Mapping[Path, set[str]],
) -> bool:
    if path == saved_search_path and ".application" in module:
        return False
    if module in identity_imports.get(path, set()):
        return True
    return module.split(".")[0] in stdlib_module_names or any(
        module == allowed or module.startswith(f"{allowed}.")
        for allowed in _CORE_PACKAGES
    )


def _import_from_violation(
    path: Path,
    node: ast.ImportFrom,
    *,
    saved_search_path: Path,
    identity_imports: Mapping[Path, set[str]],
    allowed_symbols: _AllowedSymbolMap,
) -> str | None:
    module = node.module or ""
    if node.level != 0:
        return f"relative:{'.' * node.level}{module}"
    path_symbols = allowed_symbols.get(path)
    permitted_symbols = None if path_symbols is None else path_symbols.get(module)
    if (
        permitted_symbols is not None
        and bool(node.names)
        and all(alias.name in permitted_symbols for alias in node.names)
    ):
        return None
    if _is_allowed_core_module(
        path,
        module,
        saved_search_path=saved_search_path,
        identity_imports=identity_imports,
    ):
        return None
    return module


def _disallowed_core_imports(
    path: Path,
    source_text: str,
    *,
    saved_search_path: Path,
    identity_imports: Mapping[Path, set[str]],
    allowed_symbols: _AllowedSymbolMap,
) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(ast.parse(source_text, filename=str(path))):
        if isinstance(node, ast.Import):
            violations.extend(
                alias.name
                for alias in node.names
                if not _is_allowed_core_module(
                    path,
                    alias.name,
                    saved_search_path=saved_search_path,
                    identity_imports=identity_imports,
                )
            )
        elif isinstance(node, ast.ImportFrom):
            violation = _import_from_violation(
                path,
                node,
                saved_search_path=saved_search_path,
                identity_imports=identity_imports,
                allowed_symbols=allowed_symbols,
            )
            if violation is not None:
                violations.append(violation)
    return violations


def test_money_and_location_core_imports_only_stdlib_or_its_own_packages() -> None:
    source, saved_search_path, identity_imports, allowed_symbols = (
        _core_import_guard_config()
    )
    for package in _CORE_PACKAGES:
        files = tuple(source.joinpath(*package.split(".")).rglob("*.py"))
        assert files, package
        for path in files:
            # The Listings guard covers draft-specific dependencies.
            if package == "marketplace.listings.domain" and path.name != "money.py":
                continue
            violations = _disallowed_core_imports(
                path,
                path.read_text(encoding="utf-8"),
                saved_search_path=saved_search_path,
                identity_imports=identity_imports,
                allowed_symbols=allowed_symbols,
            )
            assert not violations, (path, violations)


@pytest.mark.parametrize(
    ("relative_path", "snippet", "expected_violation"),
    [
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.identity.domain.values import UserId\n",
            None,
        ),
        (
            "marketplace/discovery/domain/criteria.py",
            "from marketplace.identity.domain.values import UserId\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/domain/location.py",
            "from marketplace.identity.domain.values import UserId\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.identity.domain.values import TrustedTelegramIdentity\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.identity.domain.values import (\n"
            "    UserId,\n"
            "    TrustedTelegramIdentity,\n"
            ")\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.identity.domain.values import *\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "import marketplace.identity.domain.values\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.identity.application.authorization import (\n"
            "    require_current_actor,\n"
            ")\n",
            "marketplace.identity.application.authorization",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.identity.domain.legal import RequiredLegalVersions\n",
            "marketplace.identity.domain.legal",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.identity.domain.permissions import is_resource_owner\n",
            "marketplace.identity.domain.permissions",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.identity.domain.rate_limits import RateLimitAction\n",
            "marketplace.identity.domain.rate_limits",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.identity.domain.user import RegisteredUser\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "import marketplace.discovery.application.search\n",
            "marketplace.discovery.application.search",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.discovery.application import search\n",
            "marketplace.discovery.application",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.discovery.application.search import PublicSearch\n",
            "marketplace.discovery.application.search",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "import fastapi\n",
            "fastapi",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "import uuid, fastapi\n",
            "fastapi",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "import uuid, marketplace.discovery.application.search\n",
            "marketplace.discovery.application.search",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from ...identity.domain.values import UserId\n",
            "relative:...identity.domain.values",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from .marketplace.identity.domain.values import UserId\n",
            "relative:.marketplace.identity.domain.values",
        ),
    ],
)
def test_saved_search_domain_import_exception_is_strictly_scoped(
    relative_path: str, snippet: str, expected_violation: str | None
) -> None:
    source, saved_search_path, identity_imports, allowed_symbols = (
        _core_import_guard_config()
    )
    violations = _disallowed_core_imports(
        source / relative_path,
        snippet,
        saved_search_path=saved_search_path,
        identity_imports=identity_imports,
        allowed_symbols=allowed_symbols,
    )
    assert violations == ([] if expected_violation is None else [expected_violation])


@pytest.mark.parametrize(
    ("relative_path", "snippet", "expected_violation"),
    [
        pytest.param(
            "marketplace/discovery/application/saved_search_criteria_edit.py",
            "from marketplace.identity.domain.values import UserId\n",
            None,
            id="criteria-edit-canonical-user-id",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_criteria_edit.py",
            "from marketplace.identity.domain.values import TelegramUserId\n",
            "marketplace.identity.domain.values",
            id="criteria-edit-other-symbol",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_criteria_edit.py",
            "from marketplace.identity.domain.values import UserId, TrustedTelegramIdentity\n",
            "marketplace.identity.domain.values",
            id="criteria-edit-mixed-symbols",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_criteria_edit.py",
            "from marketplace.identity.domain.values import *\n",
            "marketplace.identity.domain.values",
            id="criteria-edit-wildcard",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_criteria_edit.py",
            "import marketplace.identity.domain.values\n",
            "marketplace.identity.domain.values",
            id="criteria-edit-whole-module",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_criteria_edit.py",
            "from marketplace.identity.domain.permissions import is_resource_owner\n",
            "marketplace.identity.domain.permissions",
            id="criteria-edit-different-module",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_criteria_edit.py",
            "from ...identity.domain.values import UserId\n",
            "relative:...identity.domain.values",
            id="criteria-edit-relative",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_criteria_preview.py",
            "from marketplace.identity.domain.values import UserId\n",
            "marketplace.identity.domain.values",
            id="criteria-edit-sibling-path",
        ),
        pytest.param(
            "marketplace/discovery/domain/saved_search_criteria_edit.py",
            "from marketplace.identity.domain.values import UserId\n",
            "marketplace.identity.domain.values",
            id="criteria-edit-different-path",
        ),
        # Positive exact-symbol probes (new SAV-02a2a1 application exceptions).
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.domain.values import UserId\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.domain.permissions import is_resource_owner\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.domain.values import UserId\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.application.ports import (\n"
            "    AuthorizationDeniedError,\n"
            ")\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.application.ports import IdentityLookup\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.application.ports import (\n"
            "    AuthorizationDeniedError,\n"
            "    IdentityLookup,\n"
            ")\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_reads.py",
            "from marketplace.identity.domain.permissions import is_resource_owner\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_reads.py",
            "from marketplace.identity.domain.values import UserId, TelegramUserId\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_read_catalog.py",
            "from marketplace.identity.domain.values import UserId\n",
            "marketplace.identity.domain.values",
        ),
        # Positive exact-symbol probes (SAV-02a2b1 service exceptions).
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.application.ports import (\n"
            "    UnregisteredUserError,\n"
            ")\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.domain.legal import RequiredLegalVersions\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.domain.user import RegistrationState\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.domain.values import (\n"
            "    TrustedTelegramIdentity,\n"
            "    UserId,\n"
            ")\n",
            None,
        ),
        # Positive exact-symbol probes (SAV-02a2a2 boundary checks exceptions).
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.values import (\n"
            "    TelegramUserId,\n"
            "    TrustedTelegramIdentity,\n"
            "    UserId,\n"
            ")\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.legal import (\n"
            "    PrivacyNoticeAcknowledgment,\n"
            "    RequiredLegalVersions,\n"
            "    TermsOfServiceAcceptance,\n"
            ")\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.user import (\n"
            "    RegisteredUser,\n"
            "    RegistrationState,\n"
            ")\n",
            None,
        ),
        # Preserved detail.py and search.py regression probes.
        (
            "marketplace/discovery/application/detail.py",
            "from marketplace.identity.application.authorization import (\n"
            "    require_current_actor,\n"
            ")\n",
            None,
        ),
        (
            "marketplace/discovery/application/detail.py",
            "from marketplace.identity.domain.rate_limits import RateLimitAction\n",
            None,
        ),
        (
            "marketplace/discovery/application/detail.py",
            "import fastapi\n",
            "fastapi",
        ),
        (
            "marketplace/discovery/application/search.py",
            "from marketplace.identity.application.authorization import (\n"
            "    require_current_actor,\n"
            ")\n",
            None,
        ),
        (
            "marketplace/discovery/application/search.py",
            "from marketplace.identity.domain.rate_limits import RateLimitAction\n",
            None,
        ),
        (
            "marketplace/discovery/application/search.py",
            "import fastapi\n",
            "fastapi",
        ),
        # Negative wildcard probes.
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.domain.values import *\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.domain.permissions import *\n",
            "marketplace.identity.domain.permissions",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.domain.values import *\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.application.ports import *\n",
            "marketplace.identity.application.ports",
        ),
        # Negative bare module-import probes.
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "import marketplace.identity.domain.values\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "import marketplace.identity.domain.permissions\n",
            "marketplace.identity.domain.permissions",
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "import uuid, marketplace.identity.domain.values\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "import marketplace.identity.domain.values\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "import marketplace.identity.application.ports\n",
            "marketplace.identity.application.ports",
        ),
        # Negative extra, unrelated, and cross-file symbol probes.
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.domain.values import TrustedTelegramIdentity\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.domain.values import (\n"
            "    UserId,\n"
            "    TrustedTelegramIdentity,\n"
            ")\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.domain.permissions import AdminPermission\n",
            "marketplace.identity.domain.permissions",
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.domain.permissions import (\n"
            "    is_resource_owner,\n"
            "    bootstrap_super_moderator,\n"
            ")\n",
            "marketplace.identity.domain.permissions",
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.application.ports import (\n"
            "    AuthorizationDeniedError,\n"
            ")\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.domain.legal import RequiredLegalVersions\n",
            "marketplace.identity.domain.legal",
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.domain.user import RegisteredUser\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.domain.values import TrustedTelegramIdentity\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.domain.values import (\n"
            "    UserId,\n"
            "    TrustedTelegramIdentity,\n"
            ")\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.application.ports import IdentityUnitOfWork\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.application.ports import (\n"
            "    AuthorizationDeniedError,\n"
            "    UnregisteredUserError,\n"
            ")\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.application.ports import (\n"
            "    IdentityLookup,\n"
            "    IdentityRepository,\n"
            ")\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.domain.permissions import is_resource_owner\n",
            "marketplace.identity.domain.permissions",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.domain.legal import RequiredLegalVersions\n",
            None,
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.domain.legal import TermsOfServiceAcceptance\n",
            "marketplace.identity.domain.legal",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.domain.user import RegisteredUser\n",
            "marketplace.identity.domain.user",
        ),
        # Negative other-module and domain-to-application probes.
        (
            "marketplace/discovery/application/catalog.py",
            "from marketplace.identity.domain.values import UserId\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/catalog.py",
            "from marketplace.identity.domain.permissions import is_resource_owner\n",
            "marketplace.identity.domain.permissions",
        ),
        (
            "marketplace/discovery/application/catalog.py",
            "from marketplace.identity.application.ports import (\n"
            "    AuthorizationDeniedError,\n"
            ")\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.discovery.application.saved_search_validation import (\n"
            "    validate_user_id,\n"
            ")\n",
            "marketplace.discovery.application.saved_search_validation",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.identity.application.ports import (\n"
            "    AuthorizationDeniedError,\n"
            ")\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/domain/criteria.py",
            "from marketplace.identity.domain.permissions import is_resource_owner\n",
            "marketplace.identity.domain.permissions",
        ),
        # Negative relative-import and framework probes.
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from ...identity.domain.values import UserId\n",
            "relative:...identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from ...identity.application.ports import AuthorizationDeniedError\n",
            "relative:...identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "import fastapi\n",
            "fastapi",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "import fastapi\n",
            "fastapi",
        ),
        # Negative probes for saved_search_boundary_checks.py (wildcard, bare,
        # extra/unrelated symbols, forbidden modules, relative imports).
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.values import *\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.legal import *\n",
            "marketplace.identity.domain.legal",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.user import *\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "import marketplace.identity.domain.values\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "import marketplace.identity.domain.legal\n",
            "marketplace.identity.domain.legal",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "import marketplace.identity.domain.user\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "import uuid, marketplace.identity.domain.user\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.values import ActorMismatchError\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.values import IdentityValidationError\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.values import (\n"
            "    UserId,\n"
            "    normalize_phone,\n"
            ")\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.legal import (\n"
            "    DirectContactDisclosureRecord,\n"
            ")\n",
            "marketplace.identity.domain.legal",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.legal import (\n"
            "    RequiredLegalVersions,\n"
            "    normalize_policy_version,\n"
            ")\n",
            "marketplace.identity.domain.legal",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.user import register_user\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.user import (\n"
            "    RegisteredUser,\n"
            "    registration_state,\n"
            ")\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.application.ports import (\n"
            "    AuthorizationDeniedError,\n"
            ")\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.application.authorization import (\n"
            "    require_current_actor,\n"
            ")\n",
            "marketplace.identity.application.authorization",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.permissions import is_resource_owner\n",
            "marketplace.identity.domain.permissions",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.domain.rate_limits import RateLimitAction\n",
            "marketplace.identity.domain.rate_limits",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from ...identity.domain.values import TelegramUserId\n",
            "relative:...identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from ...identity.domain.legal import RequiredLegalVersions\n",
            "relative:...identity.domain.legal",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from ...identity.domain.user import RegisteredUser\n",
            "relative:...identity.domain.user",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "import fastapi\n",
            "fastapi",
        ),
        # Negative cross-file probes confirming boundary-only symbols stay excluded.
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.domain.values import TelegramUserId\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.domain.user import RegistrationState\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.domain.values import TelegramUserId\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_ports.py",
            "from marketplace.identity.domain.user import RegistrationState\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/application/catalog.py",
            "from marketplace.identity.domain.values import TelegramUserId\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/catalog.py",
            "from marketplace.identity.domain.legal import RequiredLegalVersions\n",
            "marketplace.identity.domain.legal",
        ),
        (
            "marketplace/discovery/application/catalog.py",
            "from marketplace.identity.domain.user import RegisteredUser\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/application/catalog.py",
            "from marketplace.identity.domain.user import RegistrationState\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.identity.domain.values import TelegramUserId\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.identity.domain.user import RegistrationState\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.discovery.application.saved_search_boundary_checks "
            "import validate_trusted_actor\n",
            "marketplace.discovery.application.saved_search_boundary_checks",
        ),
        # Negative probes for saved_search_service.py (wildcard, bare,
        # extra/unrelated symbols, forbidden modules, relative, framework).
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.application.ports import *\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.domain.legal import *\n",
            "marketplace.identity.domain.legal",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.domain.user import *\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.domain.values import *\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "import marketplace.identity.application.ports\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "import marketplace.identity.domain.values\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "import uuid, marketplace.identity.domain.user\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.application.ports import IdentityUnitOfWork\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.application.ports import (\n"
            "    UnregisteredUserError,\n"
            "    AuthorizationDeniedError,\n"
            ")\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.domain.legal import (\n"
            "    DirectContactDisclosureRecord,\n"
            ")\n",
            "marketplace.identity.domain.legal",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.domain.user import RegisteredUser\n",
            "marketplace.identity.domain.user",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.domain.values import (\n"
            "    UserId,\n"
            "    normalize_phone,\n"
            ")\n",
            "marketplace.identity.domain.values",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.application.authorization import (\n"
            "    require_current_actor,\n"
            ")\n",
            "marketplace.identity.application.authorization",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.domain.permissions import is_resource_owner\n",
            "marketplace.identity.domain.permissions",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from marketplace.identity.domain.rate_limits import RateLimitAction\n",
            "marketplace.identity.domain.rate_limits",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "from ...identity.application.ports import UnregisteredUserError\n",
            "relative:...identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_service.py",
            "import fastapi\n",
            "fastapi",
        ),
        # Negative cross-file probes for SAV-02a2b1 port/service symbols.
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.application.ports import IdentityLookup\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_validation.py",
            "from marketplace.identity.application.ports import (\n"
            "    UnregisteredUserError,\n"
            ")\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.application.ports import IdentityLookup\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/saved_search_boundary_checks.py",
            "from marketplace.identity.application.ports import (\n"
            "    UnregisteredUserError,\n"
            ")\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/catalog.py",
            "from marketplace.identity.application.ports import IdentityLookup\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/application/catalog.py",
            "from marketplace.identity.application.ports import (\n"
            "    UnregisteredUserError,\n"
            ")\n",
            "marketplace.identity.application.ports",
        ),
        (
            "marketplace/discovery/domain/saved_search.py",
            "from marketplace.discovery.application.saved_search_service import (\n"
            "    SavedSearchService,\n"
            ")\n",
            "marketplace.discovery.application.saved_search_service",
        ),
        # Exact SAV-03e removal service dependency exceptions.
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.application.ports import UnregisteredUserError\n",
            None,
            id="removal-allow-ports-UnregisteredUserError",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.application.ports import IdentityLookup\n",
            "marketplace.identity.application.ports",
            id="removal-reject-ports-forbidden",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.application.ports import "
            "UnregisteredUserError, IdentityLookup\n",
            "marketplace.identity.application.ports",
            id="removal-reject-ports-mixed",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "import marketplace.identity.application.ports\n",
            "marketplace.identity.application.ports",
            id="removal-reject-ports-bare",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.application.ports import *\n",
            "marketplace.identity.application.ports",
            id="removal-reject-ports-wildcard",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from ...identity.application.ports import UnregisteredUserError\n",
            "relative:...identity.application.ports",
            id="removal-reject-ports-relative",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_unlisted.py",
            "from marketplace.identity.application.ports import UnregisteredUserError\n",
            "marketplace.identity.application.ports",
            id="removal-reject-ports-unlisted-sibling",
        ),
        pytest.param(
            "marketplace/discovery/domain/saved_search_removal.py",
            "from marketplace.identity.application.ports import UnregisteredUserError\n",
            "marketplace.identity.application.ports",
            id="removal-reject-ports-domain-same-name",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.permissions import is_resource_owner\n",
            None,
            id="removal-allow-permissions-is_resource_owner",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.permissions import "
            "is_resource_participant\n",
            "marketplace.identity.domain.permissions",
            id="removal-reject-permissions-forbidden",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.permissions import "
            "is_resource_owner, is_resource_participant\n",
            "marketplace.identity.domain.permissions",
            id="removal-reject-permissions-mixed",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "import marketplace.identity.domain.permissions\n",
            "marketplace.identity.domain.permissions",
            id="removal-reject-permissions-bare",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.permissions import *\n",
            "marketplace.identity.domain.permissions",
            id="removal-reject-permissions-wildcard",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from ...identity.domain.permissions import is_resource_owner\n",
            "relative:...identity.domain.permissions",
            id="removal-reject-permissions-relative",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_unlisted.py",
            "from marketplace.identity.domain.permissions import is_resource_owner\n",
            "marketplace.identity.domain.permissions",
            id="removal-reject-permissions-unlisted-sibling",
        ),
        pytest.param(
            "marketplace/discovery/domain/saved_search_removal.py",
            "from marketplace.identity.domain.permissions import is_resource_owner\n",
            "marketplace.identity.domain.permissions",
            id="removal-reject-permissions-domain-same-name",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.user import RegistrationState\n",
            None,
            id="removal-allow-user-RegistrationState",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.user import RegisteredUser\n",
            "marketplace.identity.domain.user",
            id="removal-reject-user-forbidden",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.user import "
            "RegistrationState, RegisteredUser\n",
            "marketplace.identity.domain.user",
            id="removal-reject-user-mixed",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "import marketplace.identity.domain.user\n",
            "marketplace.identity.domain.user",
            id="removal-reject-user-bare",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.user import *\n",
            "marketplace.identity.domain.user",
            id="removal-reject-user-wildcard",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from ...identity.domain.user import RegistrationState\n",
            "relative:...identity.domain.user",
            id="removal-reject-user-relative",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_unlisted.py",
            "from marketplace.identity.domain.user import RegistrationState\n",
            "marketplace.identity.domain.user",
            id="removal-reject-user-unlisted-sibling",
        ),
        pytest.param(
            "marketplace/discovery/domain/saved_search_removal.py",
            "from marketplace.identity.domain.user import RegistrationState\n",
            "marketplace.identity.domain.user",
            id="removal-reject-user-domain-same-name",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.values import TrustedTelegramIdentity\n",
            None,
            id="removal-allow-values-TrustedTelegramIdentity",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.values import UserId\n",
            None,
            id="removal-allow-values-UserId",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.values import "
            "TrustedTelegramIdentity, UserId\n",
            None,
            id="removal-allow-values-together",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.values import TelegramUserId\n",
            "marketplace.identity.domain.values",
            id="removal-reject-values-forbidden",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.values import "
            "TrustedTelegramIdentity, UserId, TelegramUserId\n",
            "marketplace.identity.domain.values",
            id="removal-reject-values-mixed",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "import marketplace.identity.domain.values\n",
            "marketplace.identity.domain.values",
            id="removal-reject-values-bare",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.values import *\n",
            "marketplace.identity.domain.values",
            id="removal-reject-values-wildcard",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from ...identity.domain.values import TrustedTelegramIdentity\n",
            "relative:...identity.domain.values",
            id="removal-reject-values-relative",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_unlisted.py",
            "from marketplace.identity.domain.values import "
            "TrustedTelegramIdentity, UserId\n",
            "marketplace.identity.domain.values",
            id="removal-reject-values-unlisted-sibling",
        ),
        pytest.param(
            "marketplace/discovery/domain/saved_search_removal.py",
            "from marketplace.identity.domain.values import "
            "TrustedTelegramIdentity, UserId\n",
            "marketplace.identity.domain.values",
            id="removal-reject-values-domain-same-name",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.domain.legal import RequiredLegalVersions\n",
            "marketplace.identity.domain.legal",
            id="removal-reject-legal",
        ),
        pytest.param(
            "marketplace/discovery/application/saved_search_removal.py",
            "from marketplace.identity.application.authorization import "
            "require_current_actor\n",
            "marketplace.identity.application.authorization",
            id="removal-reject-authorization",
        ),
    ],
)
def test_saved_search_application_import_exceptions_are_strictly_scoped(
    relative_path: str, snippet: str, expected_violation: str | None
) -> None:
    source, saved_search_path, identity_imports, allowed_symbols = (
        _core_import_guard_config()
    )
    violations = _disallowed_core_imports(
        source / relative_path,
        snippet,
        saved_search_path=saved_search_path,
        identity_imports=identity_imports,
        allowed_symbols=allowed_symbols,
    )
    assert violations == ([] if expected_violation is None else [expected_violation])
