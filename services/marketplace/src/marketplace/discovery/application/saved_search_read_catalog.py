"""Reconcile current and historical catalog evidence for owner-only saved-search reads."""

from marketplace.discovery.application.saved_search_boundary_checks import (
    validate_active_cities,
    validate_city_catalog_entry,
    validate_city_disambiguation,
    validate_city_lookup_response,
)
from marketplace.discovery.application.saved_search_ports import (
    SavedSearchUnitOfWork,
    raise_sanitized,
)
from marketplace.discovery.domain.location import CityCatalogEntry, CityId, CityStatus
from marketplace.discovery.domain.saved_search import SavedSearchValidity

type CityProjection = tuple[SavedSearchValidity, str]


def _agree(left: CityCatalogEntry, right: CityCatalogEntry) -> bool:
    # Dataclass equality includes merge target and region, but Decimal equality
    # alone cannot distinguish different representations of the same coordinate.
    if left != right:
        return False
    if left.center is None or right.center is None:
        return left.center is right.center
    return (
        left.center.latitude.as_tuple() == right.center.latitude.as_tuple()
        and left.center.longitude.as_tuple() == right.center.longitude.as_tuple()
    )


def _record_entry(
    seen: dict[CityId, CityCatalogEntry], entry: CityCatalogEntry
) -> None:
    counterpart = seen.setdefault(entry.city_id, entry)
    if not _agree(counterpart, entry):
        raise ValueError("Contradictory catalog identity")


def _exact_group(
    raw: object, name: str, seen: dict[CityId, CityCatalogEntry]
) -> dict[CityId, CityCatalogEntry]:
    if type(raw) is not tuple:
        raise ValueError("Invalid exact-name collection")
    by_id: dict[CityId, CityCatalogEntry] = {}
    regions: set[tuple[str, str]] = set()
    for item in raw:
        entry = validate_city_catalog_entry(item)
        region = (entry.country_code, entry.region_name)
        if entry.name_ru != name or entry.city_id in by_id or region in regions:
            raise ValueError("Invalid exact-name identity")
        _record_entry(seen, entry)
        by_id[entry.city_id] = entry
        regions.add(region)
    return by_id


async def _project(
    uow: SavedSearchUnitOfWork, ids: set[CityId]
) -> dict[CityId, CityProjection]:
    catalog = uow.city_catalog
    active = validate_active_cities(await catalog.list_active())
    seen = {entry.city_id: entry for entry in active}
    if len({(e.country_code, e.region_name, e.name_ru) for e in active}) != len(active):
        raise ValueError("Duplicate active catalog place")
    selected: dict[str, list[CityCatalogEntry]] = {}
    for city_id in sorted(ids, key=lambda city_id: city_id.value):
        entry = validate_city_lookup_response(city_id, await catalog.get_by_id(city_id))
        if entry is None:
            raise ValueError("Referenced city missing")
        validate_city_disambiguation(entry, active)
        _record_entry(seen, entry)
        selected.setdefault(entry.name_ru, []).append(entry)
    names = uow.city_names
    projections: dict[CityId, CityProjection] = {}
    for name, entries in selected.items():
        group = _exact_group(await names.list_by_exact_name(name), name, seen)
        current_ids = {e.city_id for e in active if e.name_ru == name}
        if current_ids != {
            i for i, e in group.items() if e.status is CityStatus.ACTIVE
        }:
            raise ValueError("Inconsistent active subset")
        for entry in entries:
            if entry.city_id not in group:
                raise ValueError("Selected city absent from exact-name group")
            validity = (
                SavedSearchValidity.VALID
                if entry.status is CityStatus.ACTIVE
                else SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE
            )
            projections[entry.city_id] = (
                validity,
                entry.disambiguated_label(duplicate_name=len(group) > 1),
            )
    return projections


async def resolve_read_cities(
    uow: SavedSearchUnitOfWork, ids: set[CityId]
) -> dict[CityId, CityProjection]:
    """Resolve each distinct reference and exact current name once in this snapshot."""
    if not ids:
        return {}
    try:
        return await _project(uow, ids)
    except Exception:
        raise_sanitized()
