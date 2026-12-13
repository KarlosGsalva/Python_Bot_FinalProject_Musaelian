"""Read-only PostgreSQL implementation of the city catalog port."""

from sqlalchemy import RowMapping, select
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.discovery.application.catalog import CityCatalogPort
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
    LocationValidationError,
)
from marketplace.discovery.infrastructure.tables import city_catalog


def _restore(row: RowMapping) -> CityCatalogEntry:
    latitude, longitude = row["center_latitude"], row["center_longitude"]
    target = row["merged_into_city_id"]
    return CityCatalogEntry(
        city_id=CityId(row["city_id"]),
        country_code=row["country_code"],
        name_ru=row["name_ru"],
        region_name=row["region_name"],
        status=CityStatus(row["status"]),
        merged_into_city_id=CityId(target) if target is not None else None,
        center=GeoPoint(latitude, longitude) if latitude is not None else None,
        max_radius_km=row["max_radius_km"],
    )


class PostgresCityCatalogRepository(CityCatalogPort):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        if not isinstance(city_id, CityId):
            raise LocationValidationError("A validated city ID is required")
        statement = select(city_catalog).where(city_catalog.c.city_id == city_id.value)
        rows = await self._session.execute(statement)
        row = rows.mappings().one_or_none()
        return _restore(row) if row is not None else None

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        columns = city_catalog.c
        statement = select(city_catalog).where(
            columns.status == CityStatus.ACTIVE.value
        )
        if country_code is not None:
            statement = statement.where(columns.country_code == country_code)
        if query is not None:
            literal = (
                query.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
            )
            statement = statement.where(
                columns.name_ru.ilike(f"%{literal}%", escape="\\")
            )
        rows = await self._session.execute(
            statement.order_by(columns.name_ru, columns.region_name, columns.city_id)
        )
        return tuple(_restore(row) for row in rows.mappings())
