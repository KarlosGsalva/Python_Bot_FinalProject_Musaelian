"""GEO-001, GEO-002, GEO-004 and GEO-009 against PostgreSQL."""

import asyncio
import os
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from psycopg.errors import (
    CheckViolation,
    ForeignKeyViolation,
    InsufficientPrivilege,
    UniqueViolation,
)
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from marketplace.db.engine import create_database_engine, create_session_factory
from marketplace.db.settings import DatabaseSettings, migration_url_from_env
from marketplace.discovery.application.catalog import CityCatalogService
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
from marketplace.discovery.infrastructure.repository import (
    PostgresCityCatalogRepository,
)
from marketplace.discovery.seed import load_seed_entries, run_seed, seed_city_catalog

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 12, 13, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
CENTER = GeoPoint(Decimal(52), Decimal(36))
FIRST = CityCatalogEntry(
    CityId(UUID(int=1)),
    "RU",
    "Железногорск",
    "Курская область",
    center=CENTER,
    max_radius_km=15,
)
SECOND = CityCatalogEntry(CityId(UUID(int=2)), "RU", FIRST.name_ru, "Красноярский край")
RETIRED = CityCatalogEntry(
    CityId(UUID(int=3)), "RU", "Старый", "Курская область", CityStatus.RETIRED
)
MERGED = CityCatalogEntry(
    CityId(UUID(int=4)),
    "RU",
    "Тест_Столица",
    "Курская область",
    CityStatus.MERGED,
    FIRST.city_id,
)


def migrator_sql(statement: str) -> list[tuple[object, ...]]:
    engine = create_engine(migration_url_from_env(os.environ), hide_parameters=True)
    try:
        with engine.begin() as connection:
            result = connection.execute(text(statement))
            return [tuple(row) for row in result] if result.returns_rows else []
    finally:
        engine.dispose()


@pytest.fixture
def catalog_database(database_settings: DatabaseSettings) -> Iterator[DatabaseSettings]:
    config = Config(Path(__file__).resolve().parents[2] / "alembic.ini")
    command.upgrade(config, "head")
    cleanup = "TRUNCATE marketplace.listing_photos, marketplace.listings, marketplace.city_catalog"
    migrator_sql(cleanup)
    try:
        yield database_settings
    finally:
        migrator_sql(cleanup)


async def seed_entries(*entries: CityCatalogEntry, now: datetime = NOW) -> int:
    engine = create_async_engine(
        migration_url_from_env(os.environ), hide_parameters=True
    )
    try:
        async with create_session_factory(engine).begin() as session:
            return await seed_city_catalog(session, entries, now=now)
    finally:
        await engine.dispose()


def read_rows() -> list[tuple[object, ...]]:
    return migrator_sql("SELECT * FROM marketplace.city_catalog ORDER BY city_id")


@pytest.mark.usefixtures("catalog_database")
def test_operator_seed_retry_preserves_all_rows_and_ids() -> None:
    environ = {
        "MARKETPLACE_MIGRATION_DATABASE_URL": migration_url_from_env(os.environ),
        "MARKETPLACE_DATABASE_URL": "unused-runtime-url",
    }
    expected_ids = {city.city_id.value for city in load_seed_entries()}
    assert asyncio.run(run_seed(environ, clock=lambda: NOW)) == len(expected_ids)
    original_rows = read_rows()
    assert {row[0] for row in original_rows} == expected_ids
    assert asyncio.run(run_seed(environ, clock=lambda: LATER)) == len(expected_ids)
    assert read_rows() == original_rows


@pytest.mark.usefixtures("catalog_database")
def test_seed_updates_lifecycle_and_labels_without_deleting_rows() -> None:
    third = replace(RETIRED, status=CityStatus.ACTIVE)
    untouched = replace(FIRST, city_id=CityId(UUID(int=99)), name_ru="Курск")
    assert asyncio.run(seed_entries(FIRST, SECOND, third, untouched)) == 4
    retired = replace(SECOND, status=CityStatus.RETIRED)
    merged = replace(third, status=CityStatus.MERGED, merged_into_city_id=FIRST.city_id)
    renamed = replace(FIRST, name_ru="Железногорск новый")
    chain = replace(MERGED, merged_into_city_id=merged.city_id)
    assert asyncio.run(seed_entries(chain, merged, renamed, retired, now=LATER)) == 4
    rows = migrator_sql(
        "SELECT city_id, name_ru, status, merged_into_city_id, created_at, updated_at "
        "FROM marketplace.city_catalog ORDER BY city_id"
    )
    assert rows == [
        (FIRST.city_id.value, renamed.name_ru, "ACTIVE", None, NOW, LATER),
        (SECOND.city_id.value, SECOND.name_ru, "RETIRED", None, NOW, LATER),
        (third.city_id.value, third.name_ru, "MERGED", FIRST.city_id.value, NOW, LATER),
        (
            chain.city_id.value,
            chain.name_ru,
            "MERGED",
            third.city_id.value,
            LATER,
            LATER,
        ),
        (untouched.city_id.value, untouched.name_ru, "ACTIVE", None, NOW, NOW),
    ]


@pytest.mark.usefixtures("catalog_database")
def test_missing_merge_target_rolls_back_the_whole_transaction() -> None:
    missing = replace(MERGED, merged_into_city_id=CityId(UUID(int=999)))
    with pytest.raises(IntegrityError) as error:
        asyncio.run(seed_entries(FIRST, missing))
    assert isinstance(error.value.orig, ForeignKeyViolation)
    assert read_rows() == []
    assert asyncio.run(seed_entries(MERGED, FIRST)) == 2


@pytest.mark.usefixtures("catalog_database")
def test_seed_inserts_a_new_merge_chain_in_one_transaction() -> None:
    intermediate = replace(MERGED, city_id=CityId(UUID(int=9)), name_ru="Промежуточный")
    chain = replace(MERGED, merged_into_city_id=intermediate.city_id)
    assert asyncio.run(seed_entries(chain, intermediate, FIRST)) == 3
    assert migrator_sql(
        "SELECT city_id, merged_into_city_id FROM marketplace.city_catalog "
        "WHERE status = 'MERGED' ORDER BY city_id"
    ) == [
        (chain.city_id.value, intermediate.city_id.value),
        (intermediate.city_id.value, FIRST.city_id.value),
    ]


def test_operator_requires_the_migrator_role(
    catalog_database: DatabaseSettings,
) -> None:
    environ = {"MARKETPLACE_MIGRATION_DATABASE_URL": catalog_database.database_url}
    with pytest.raises(ValueError, match="requires the marketplace_migrator role"):
        asyncio.run(run_seed(environ))
    assert read_rows() == []


@pytest.mark.usefixtures("catalog_database")
def test_concurrent_retries_seed_one_copy_of_each_city() -> None:
    async def seed_concurrently() -> None:
        await asyncio.gather(
            seed_entries(FIRST, MERGED),
            seed_entries(MERGED, FIRST, now=LATER),
        )

    asyncio.run(seed_concurrently())
    rows = read_rows()
    assert [row[0] for row in rows] == [FIRST.city_id.value, MERGED.city_id.value]
    assert rows[0][-2:] == rows[1][-2:]
    assert rows[0][-2] == rows[0][-1]


def test_catalog_runtime_service(catalog_database: DatabaseSettings) -> None:
    asyncio.run(verify_catalog_runtime(catalog_database))


async def verify_catalog_runtime(settings: DatabaseSettings) -> None:
    symbols = (
        CityCatalogEntry(CityId(UUID(int=5)), "RU", r"Тест%_\Город", "Курская область"),
        CityCatalogEntry(CityId(UUID(int=6)), "RU", "Тестгород", "Курская область"),
        CityCatalogEntry(CityId(UUID(int=7)), "KZ", FIRST.name_ru, "Тестовая область"),
    )
    await seed_entries(MERGED, SECOND, RETIRED, FIRST, *symbols)
    engine = create_database_engine(settings)
    try:
        async with create_session_factory(engine).begin() as session:
            await verify_lookups(session)
            await verify_filters(session, symbols)
    finally:
        await engine.dispose()


async def verify_lookups(session: AsyncSession) -> None:
    result = await session.execute(
        text("SELECT current_user, current_setting('transaction_isolation')")
    )
    assert result.one() == ("marketplace_app", "read committed")
    repository = PostgresCityCatalogRepository(session)
    service = CityCatalogService(repository)
    assert await service.resolve_active_city(FIRST.city_id) == FIRST
    for city in (RETIRED, MERGED):
        assert await service.resolve_existing_city(city.city_id) == city
        with pytest.raises(InactiveCityError):
            await service.resolve_active_city(city.city_id)
    with pytest.raises(UnknownCityError):
        await service.resolve_active_city(CityId(UUID(int=999)))
    with pytest.raises(LocationValidationError):
        await repository.get_by_id(cast("CityId", FIRST.city_id.value))
    assert await service.validate_location(FIRST.city_id) == ListingLocation(
        FIRST.city_id
    )
    close = GeoPoint(Decimal("52.01"), CENTER.longitude)
    assert await service.validate_location(FIRST.city_id, close) == ListingLocation(
        FIRST.city_id, close
    )
    far = GeoPoint(Decimal("54"), CENTER.longitude)
    with pytest.raises(LocationValidationError, match="outside the city radius"):
        await service.validate_location(FIRST.city_id, far)


async def verify_filters(
    session: AsyncSession, symbols: tuple[CityCatalogEntry, ...]
) -> None:
    repository = PostgresCityCatalogRepository(session)
    service = CityCatalogService(repository)
    cities = await service.list_selectable_cities(country_code="RU", query="ЛЕЗНО")
    assert cities == (
        (SECOND, "Железногорск, Красноярский край"),
        (FIRST, "Железногорск, Курская область"),
    )
    assert await repository.list_active(country_code="KZ") == (symbols[2],)
    assert len(await repository.list_active()) == 5
    assert await repository.list_active(query="Старый") == ()
    for literal in ("%", "_", "\\", r"%_\Г"):
        assert await repository.list_active(country_code="RU", query=literal) == (
            symbols[0],
        )


@pytest.mark.parametrize(
    ("columns", "values"),
    [
        ("country_code", "'ru'"),
        ("name_ru", "'   '"),
        ("region_name", "'   '"),
        ("status", "'PENDING'"),
        ("status", "'MERGED'"),
        ("merged_into_city_id", "'00000000-0000-0000-0000-000000000001'"),
        (
            "status, merged_into_city_id",
            "'MERGED', '00000000-0000-0000-0000-000000000099'",
        ),
        ("center_latitude", "10"),
        ("center_latitude, center_longitude", "91, 36"),
        ("center_latitude, center_longitude", "52, 181"),
        ("max_radius_km", "10"),
        ("center_latitude, center_longitude, max_radius_km", "52, 36, 501"),
        ("updated_at", "'2026-01-01'"),
    ],
)
@pytest.mark.usefixtures("catalog_database")
def test_database_check_constraints(columns: str, values: str) -> None:
    asyncio.run(seed_entries(FIRST))
    migrator_sql(
        "INSERT INTO marketplace.city_catalog "
        "(city_id, country_code, name_ru, region_name, created_at, updated_at) VALUES "
        "('00000000-0000-0000-0000-000000000099', 'RU', 'Город', 'Регион', "
        "'2026-12-13', '2026-12-13')"
    )
    with pytest.raises(IntegrityError) as error:
        migrator_sql(
            f"UPDATE marketplace.city_catalog SET ({columns}) = ROW({values}) "
            "WHERE city_id = '00000000-0000-0000-0000-000000000099'"
        )
    assert isinstance(error.value.orig, CheckViolation)


@pytest.mark.usefixtures("catalog_database")
def test_unique_key_and_restrictive_merge_fk() -> None:
    asyncio.run(seed_entries(FIRST, MERGED))
    with pytest.raises(IntegrityError) as duplicate:
        asyncio.run(seed_entries(replace(FIRST, city_id=CityId(UUID(int=99)))))
    assert isinstance(duplicate.value.orig, UniqueViolation)
    with pytest.raises(IntegrityError) as referenced:
        migrator_sql(
            f"DELETE FROM marketplace.city_catalog WHERE city_id = '{FIRST.city_id.value}'"
        )
    assert isinstance(referenced.value.orig, ForeignKeyViolation)
    assert len(read_rows()) == 2


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO marketplace.city_catalog DEFAULT VALUES",
        "UPDATE marketplace.city_catalog SET name_ru = 'denied'",
        "DELETE FROM marketplace.city_catalog",
    ],
)
def test_runtime_cannot_write(
    catalog_database: DatabaseSettings, statement: str
) -> None:
    async def execute_as_runtime() -> None:
        engine = create_database_engine(catalog_database)
        try:
            async with engine.begin() as connection:
                await connection.execute(text(statement))
        finally:
            await engine.dispose()

    with pytest.raises(ProgrammingError) as error:
        asyncio.run(execute_as_runtime())
    assert isinstance(error.value.orig, InsufficientPrivilege)
