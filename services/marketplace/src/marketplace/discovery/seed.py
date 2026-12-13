"""Explicit operator entry point for installing the curated city catalog.

The bundled catalog uses reference coordinates from GeoNames (2026-12-13),
https://www.geonames.org/, under https://creativecommons.org/licenses/by/4.0/.
City selection, display labels and sanity radii are curated for Marketplace.
"""

import asyncio
import json
import os
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from importlib.resources import files
from uuid import UUID

from sqlalchemy import func, text, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from marketplace.db.engine import create_session_factory
from marketplace.db.settings import migration_url_from_env
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
)
from marketplace.discovery.infrastructure.tables import city_catalog

_REQUIRED_FIELDS = {"city_id", "country_code", "name_ru", "region_name"}
_ALLOWED_FIELDS = _REQUIRED_FIELDS | {
    "status",
    "merged_into_city_id",
    "center_latitude",
    "center_longitude",
    "max_radius_km",
}


def _parse_city_id(value: object) -> CityId:
    if not isinstance(value, str):
        raise ValueError("Seed city IDs must be UUID strings")
    return CityId(UUID(value))


def _parse_coordinate(value: object) -> Decimal:
    if type(value) is int:
        return Decimal(value)
    if isinstance(value, Decimal):
        return value
    raise ValueError("Seed coordinates must be a pair of numbers")


def _parse_entry(record: object) -> CityCatalogEntry:
    if not isinstance(record, dict):
        raise ValueError("Each seed entry must be an object")
    if not _REQUIRED_FIELDS <= record.keys() <= _ALLOWED_FIELDS:
        raise ValueError("Seed entry has missing or unknown fields")
    latitude = record.get("center_latitude")
    longitude = record.get("center_longitude")
    center = None
    if latitude is not None or longitude is not None:
        center = GeoPoint(_parse_coordinate(latitude), _parse_coordinate(longitude))
    target = record.get("merged_into_city_id")
    return CityCatalogEntry(
        city_id=_parse_city_id(record["city_id"]),
        country_code=record["country_code"],
        name_ru=record["name_ru"],
        region_name=record["region_name"],
        status=CityStatus(record.get("status", CityStatus.ACTIVE.value)),
        merged_into_city_id=_parse_city_id(target) if target is not None else None,
        center=center,
        max_radius_km=record.get("max_radius_km"),
    )


def load_seed_entries(raw: str | None = None) -> tuple[CityCatalogEntry, ...]:
    """Parse and validate the entire seed before opening a database connection."""
    if raw is None:
        package = files("marketplace.discovery.infrastructure")
        raw = package.joinpath("city_seed.json").read_text(encoding="utf-8")
    payload = json.loads(raw, parse_float=Decimal, parse_constant=Decimal)
    if not isinstance(payload, list):
        raise ValueError("The city seed must be an array")
    entries = tuple(_parse_entry(record) for record in payload)
    ids = {entry.city_id for entry in entries}
    if len(ids) != len(entries):
        raise ValueError("Duplicate seed city ID")
    names = {
        (entry.country_code, entry.region_name, entry.name_ru) for entry in entries
    }
    if len(names) != len(entries):
        raise ValueError("Duplicate seed city name within a country and region")
    targets = {entry.merged_into_city_id for entry in entries}
    if targets - ids - {None}:
        raise ValueError("Seed merge target is missing from the catalog")
    return entries


def _seed_row(entry: CityCatalogEntry, now: datetime) -> dict[str, object]:
    target = entry.merged_into_city_id
    center = entry.center
    return {
        "city_id": entry.city_id.value,
        "country_code": entry.country_code,
        "name_ru": entry.name_ru,
        "region_name": entry.region_name,
        "status": entry.status.value,
        "merged_into_city_id": target.value if target is not None else None,
        "center_latitude": center.latitude if center is not None else None,
        "center_longitude": center.longitude if center is not None else None,
        "max_radius_km": entry.max_radius_km,
        "created_at": now,
        "updated_at": now,
    }


async def _upsert_rows(session: AsyncSession, rows: list[dict[str, object]]) -> None:
    statement = insert(city_catalog).values(rows)
    columns = city_catalog.c
    excluded = statement.excluded
    fields = {
        column.name: excluded[column.name]
        for column in columns
        if column.name not in {"city_id", "created_at", "updated_at"}
    }
    current = tuple_(*(columns[name] for name in fields))
    incoming = tuple_(*fields.values())
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[columns.city_id],
            set_={
                **fields,
                "updated_at": func.greatest(columns.updated_at, excluded.updated_at),
            },
            where=current.is_distinct_from(incoming),
        )
    )


async def seed_city_catalog(
    session: AsyncSession, entries: tuple[CityCatalogEntry, ...], *, now: datetime
) -> int:
    """Upsert catalog rows in the caller's transaction and return the input count."""
    if now.utcoffset() is None:
        raise ValueError("The city seed timestamp must be timezone aware")
    now = now.astimezone(UTC)
    lock = text("LOCK TABLE marketplace.city_catalog IN SHARE ROW EXCLUSIVE MODE")
    await session.execute(lock)
    ordered = sorted(entries, key=lambda city: city.city_id.value)
    for merged in (False, True):
        # A single statement also lets newly merged rows reference each other.
        rows = [
            _seed_row(entry, now)
            for entry in ordered
            if (entry.status is CityStatus.MERGED) == merged
        ]
        if rows:
            await _upsert_rows(session, rows)
    return len(entries)


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def run_seed(
    environ: Mapping[str, str], *, clock: Callable[[], datetime] = _utc_now
) -> int:
    url = migration_url_from_env(environ)
    entries = load_seed_entries()
    engine = create_async_engine(
        url, hide_parameters=True, isolation_level="READ COMMITTED"
    )
    try:
        async with create_session_factory(engine).begin() as session:
            role = await session.scalar(text("SELECT current_user"))
            if role != "marketplace_migrator":
                raise ValueError("City seeding requires the marketplace_migrator role")
            return await seed_city_catalog(session, entries, now=clock())
    finally:
        await engine.dispose()


def main(environ: Mapping[str, str] | None = None) -> int:
    try:
        asyncio.run(run_seed(os.environ if environ is None else environ))
        return 0
    except ValueError:
        message = "Invalid city seed data or MARKETPLACE_MIGRATION_DATABASE_URL configuration."
    except Exception:
        message = "City catalog seed failed. Check database access and migrations."
    print(message, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
