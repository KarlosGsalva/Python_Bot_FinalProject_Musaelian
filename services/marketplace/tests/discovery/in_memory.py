from marketplace.discovery.domain.location import CityCatalogEntry, CityId, CityStatus


class InMemoryCityCatalog:
    def __init__(self, entries: tuple[CityCatalogEntry, ...]) -> None:
        self._entries = {entry.city_id: entry for entry in entries}

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        return self._entries.get(city_id)

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        return tuple(
            entry
            for entry in self._entries.values()
            if entry.status is CityStatus.ACTIVE
            and (country_code is None or entry.country_code == country_code)
            and (query is None or query.casefold() in entry.name_ru.casefold())
        )
