"""GEO-001 validation of the bundled operator seed and its CLI boundary."""

import json
import os
import subprocess
import sys
from decimal import Decimal
from uuid import UUID

import pytest

from marketplace.discovery.domain.location import CityStatus
from marketplace.discovery.seed import load_seed_entries


def seed_record(city_id: int = 1, **changes: object) -> dict[str, object]:
    return {
        "city_id": str(UUID(int=city_id)),
        "country_code": "RU",
        "name_ru": "Москва",
        "region_name": "Москва",
        "center_latitude": 55.7558,
        "center_longitude": 37.6176,
        "max_radius_km": 50,
        **changes,
    }


def test_bundled_curated_seed() -> None:
    entries = load_seed_entries()
    assert 55 <= len(entries) <= 65
    assert entries == load_seed_entries()
    assert len({city.city_id for city in entries}) == len(entries)
    assert len(
        {(city.country_code, city.region_name, city.name_ru) for city in entries}
    ) == len(entries)
    assert {city.region_name for city in entries if city.name_ru == "Железногорск"} >= {
        "Курская область",
        "Красноярский край",
    }
    for city in entries:
        assert city.country_code == "RU"
        assert city.status is CityStatus.ACTIVE
        assert city.center is not None
        assert Decimal(41) <= city.center.latitude <= Decimal(82)
        assert Decimal(19) <= city.center.longitude <= Decimal(180)
        assert city.max_radius_km is not None and 1 <= city.max_radius_km <= 500


@pytest.mark.parametrize("raw", ["{", "{}", "[null]", "[42]", "[{}]"])
def test_rejects_malformed_seed(raw: str) -> None:
    with pytest.raises(ValueError):
        load_seed_entries(raw)


@pytest.mark.parametrize(
    "changes",
    [
        {"city_id": "not-a-uuid"},
        {"country_code": "ru"},
        {"name_ru": " "},
        {"center_latitude": 91},
        {"center_latitude": float("nan")},
        {"center_latitude": 55.1234567},
        {"center_latitude": True},
        {"center_longitude": None},
        {"max_radius_km": True},
        {"max_radius_km": 501},
        {"status": "UNSUPPORTED"},
        {"status": "MERGED"},
        {"merged_into_city_id": str(UUID(int=2))},
        {"status": "MERGED", "merged_into_city_id": str(UUID(int=1))},
        {"status": "MERGED", "merged_into_city_id": str(UUID(int=2))},
    ],
)
def test_rejects_invalid_entries(changes: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        load_seed_entries(json.dumps([seed_record() | changes]))


@pytest.mark.parametrize("second", [seed_record(name_ru="Тула"), seed_record(2)])
def test_rejects_duplicate_id_or_natural_key(second: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        load_seed_entries(json.dumps([seed_record(), second]))


def test_reads_inactive_states_and_resolves_merge_references_in_payload() -> None:
    target = seed_record(
        2,
        name_ru="Тула",
        center_latitude=None,
        center_longitude=None,
        max_radius_km=None,
    )
    merged = seed_record(status="MERGED", merged_into_city_id=target["city_id"])
    retired = seed_record(3, name_ru="Тверь", status="RETIRED")
    entries = load_seed_entries(json.dumps([merged, target, retired]))
    assert [city.status for city in entries] == [
        CityStatus.MERGED,
        CityStatus.ACTIVE,
        CityStatus.RETIRED,
    ]
    assert entries[0].merged_into_city_id == entries[1].city_id
    assert entries[1].center is None
    assert entries[0].center is not None
    assert entries[0].center.latitude == Decimal("55.755800")


@pytest.mark.parametrize("migration_url", [None, "invalid-url-secret-marker"])
def test_cli_rejects_missing_or_invalid_migration_url(
    migration_url: str | None,
) -> None:
    environ = os.environ.copy()
    environ.pop("MARKETPLACE_MIGRATION_DATABASE_URL", None)
    if migration_url is not None:
        environ["MARKETPLACE_MIGRATION_DATABASE_URL"] = migration_url
    environ["MARKETPLACE_DATABASE_URL"] = (
        "postgresql+psycopg://marketplace_app:runtime-secret-marker@127.0.0.1:1/marketplace"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "marketplace.discovery.seed"],
        env=environ,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert "MARKETPLACE_MIGRATION_DATABASE_URL" in result.stderr
    for secret in ("secret-marker", "Traceback", "://"):
        assert secret not in result.stderr
