"""Historical catalog and transaction-bound read contracts."""

import asyncio
from dataclasses import replace
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from marketplace.discovery.application.saved_search_boundary_checks import (
    validate_city_disambiguation,
)
from marketplace.discovery.application.saved_search_ports import (
    SavedSearchUnavailableError,
    SavedSearchUnitOfWork,
)
from marketplace.discovery.domain.location import CityCatalogEntry, CityId, CityStatus
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.values import UserId

_FIX = run_path(str(Path(__file__).with_name("in_memory.py")))
_A = CityCatalogEntry(
    CityId(UUID(int=1)),
    "RU",
    "Железногорск",
    "Красноярский край",
    status=CityStatus.RETIRED,
)
_B = CityCatalogEntry(
    CityId(UUID(int=2)),
    "RU",
    "Железногорск",
    "Курская область",
    status=CityStatus.RETIRED,
)
_C = replace(
    _A,
    city_id=CityId(UUID(int=3)),
    name_ru="Железногорск-Илимский",
    status=CityStatus.ACTIVE,
)


def test_fixture_reads_committed_exact_name_all_statuses_and_versions() -> None:
    owner = UserId(UUID(int=10))
    versions = RequiredLegalVersions("terms", "privacy")
    store = _FIX["InMemorySavedSearchStore"](
        cities={x.city_id: x for x in (_A, _B, _C)},
        required_legal_versions=versions,
        access_by_user={owner: True},
    )

    async def scenario() -> None:
        async with _FIX["InMemorySavedSearchUnitOfWork"](store) as uow:
            assert uow.required_legal_versions == versions
            assert await uow.access_policy.can_read_saved_searches(owner) is False
            store.read_access_by_user[owner] = True
            store.cities.pop(_B.city_id)
            assert await uow.city_names.list_by_exact_name(_A.name_ru) == (_A, _B)
            assert await uow.access_policy.can_read_saved_searches(owner) is False
        async with _FIX["InMemorySavedSearchUnitOfWork"](store) as fresh:
            assert await fresh.city_names.list_by_exact_name(_A.name_ru) == (_A,)
            assert await fresh.access_policy.can_read_saved_searches(owner) is True

    asyncio.run(scenario())


def test_qualified_inactive_labels() -> None:
    from marketplace.discovery.application.saved_search_read_catalog import (
        resolve_read_cities,
    )

    # Active-only evidence still cannot distinguish these two historical references.
    assert not validate_city_disambiguation(_A, (_C,)).has_other_active_homonym
    store = _FIX["InMemorySavedSearchStore"](
        cities={x.city_id: x for x in (_A, _B, _C)}
    )

    async def scenario() -> tuple[str, ...]:
        async with _FIX["InMemorySavedSearchUnitOfWork"](store) as uow:
            projected = await resolve_read_cities(uow, {_A.city_id, _B.city_id})
            return tuple(projected[c.city_id][1] for c in (_A, _B))

    labels = asyncio.run(scenario())
    assert labels == (
        "Железногорск, Красноярский край",
        "Железногорск, Курская область",
    )


@pytest.mark.parametrize(
    "kind",
    [
        "missing",
        "list",
        "wrong_name",
        "duplicate_id",
        "duplicate_place",
        "missing_selected",
        "wrong_status",
        "active_disagrees",
        "active_id_renamed",
        "wrong_merge_target",
        "foreign_type",
        "catalog_error",
        "historical_error",
    ],
)
def test_contradictory_evidence_fails_closed(kind: str) -> None:
    from marketplace.discovery.application.saved_search_read_catalog import (
        resolve_read_cities,
    )

    selected = replace(_A, status=CityStatus.MERGED, merged_into_city_id=_C.city_id)
    active = replace(_B, status=CityStatus.ACTIVE)
    catalog = SimpleNamespace(
        get_by_id=AsyncMock(return_value=selected),
        list_active=AsyncMock(return_value=(active, _C)),
    )
    values: dict[str, object] = {
        "list": [selected, active],
        "wrong_name": (selected, active, _C),
        "duplicate_id": (selected, active, selected),
        "duplicate_place": (
            selected,
            active,
            replace(selected, city_id=CityId(UUID(int=43))),
        ),
        "missing_selected": (active,),
        "wrong_status": (
            replace(selected, status=CityStatus.RETIRED, merged_into_city_id=None),
            active,
        ),
        "active_disagrees": (selected,),
        "foreign_type": (selected, active, object()),
        "wrong_merge_target": (
            replace(selected, merged_into_city_id=active.city_id),
            active,
        ),
        "active_id_renamed": (
            selected,
            active,
            replace(_A, city_id=_C.city_id, region_name="Третий"),
        ),
    }
    names = SimpleNamespace(
        list_by_exact_name=AsyncMock(return_value=values.get(kind, (selected, active)))
    )
    if kind == "missing":
        catalog.get_by_id.return_value = None
    if kind == "catalog_error":
        catalog.get_by_id.side_effect = ValueError("private-payload")
    if kind == "historical_error":
        names.list_by_exact_name.side_effect = ValueError("private-payload")
    uow = cast(
        SavedSearchUnitOfWork, SimpleNamespace(city_catalog=catalog, city_names=names)
    )
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(resolve_read_cities(uow, {_A.city_id}))
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert "private-payload" not in repr(caught.value)


@pytest.mark.parametrize(
    "kind",
    [
        "reference_center",
        "radius",
        "cross_group_id",
        "duplicate_active_place",
        "bad_element",
        "empty_group",
    ],
)
def test_full_catalog_identity_is_checked(kind: str) -> None:
    from decimal import Decimal

    from marketplace.discovery.application.saved_search_read_catalog import (
        resolve_read_cities,
    )
    from marketplace.discovery.domain.location import GeoPoint

    base = replace(
        _A,
        status=CityStatus.ACTIVE,
        center=GeoPoint(Decimal("51.123456"), Decimal("35.123456")),
        max_radius_km=5,
    )
    active = (base, _C)
    raw: object = (base,)
    if kind == "reference_center":
        raw = (
            replace(base, center=GeoPoint(Decimal("51.120000"), Decimal("35.123456"))),
        )
    elif kind == "radius":
        raw = (replace(base, max_radius_km=6),)
    elif kind == "cross_group_id":
        raw = (base, replace(_A, city_id=_C.city_id, region_name="Третий"))
    elif kind == "duplicate_active_place":
        active = (base, _C, replace(_C, city_id=CityId(UUID(int=81))))
    elif kind == "bad_element":
        raw = (base, object.__new__(CityCatalogEntry))
    else:
        raw = ()
    cat = SimpleNamespace(
        list_active=AsyncMock(return_value=active),
        get_by_id=AsyncMock(side_effect={base.city_id: base, _C.city_id: _C}.get),
    )
    names = SimpleNamespace(
        list_by_exact_name=AsyncMock(
            side_effect={base.name_ru: raw, _C.name_ru: (_C,)}.get
        )
    )
    uow = cast(
        SavedSearchUnitOfWork, SimpleNamespace(city_catalog=cat, city_names=names)
    )
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(resolve_read_cities(uow, {base.city_id, _C.city_id}))
    assert caught.value.__cause__ is caught.value.__context__ is None
