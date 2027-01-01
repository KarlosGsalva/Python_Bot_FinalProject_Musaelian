"""Application behavior of preparing a saved-search criteria edit."""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import NoReturn, cast
from uuid import UUID

import pytest

from marketplace.discovery.application.catalog import CityCatalogPort
from marketplace.discovery.application.saved_search_criteria_edit import (
    prepare_criteria_replacement,
)
from marketplace.discovery.application.saved_search_ports import (
    SavedSearchNotFoundError,
    SavedSearchUnavailableError,
)
from marketplace.discovery.application.saved_search_validation import (
    validate_stored_record,
)
from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
)
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
    GeoPoint,
    InactiveCityError,
    UnknownCityError,
)
from marketplace.discovery.domain.radius_matching import RadiusFilter
from marketplace.discovery.domain.saved_search import (
    DuplicateSavedSearchError,
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchRadiusNotAuthorizedError,
    SavedSearchValidationError,
)
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.money import Currency, RentalPeriodUnit

InMemoryCityCatalog = cast(
    Callable[[tuple[CityCatalogEntry, ...]], CityCatalogPort],
    run_path(str(Path(__file__).with_name("in_memory.py")))["InMemoryCityCatalog"],
)
OWNER = UserId(UUID(int=1))
CREATED = datetime(2026, 12, 31, 12, tzinfo=UTC)


def test_replacement_changes_owned_criteria() -> None:
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(keyword=KeywordFilter("tent")),
        created_at=CREATED,
    )
    result = asyncio.run(
        prepare_criteria_replacement(
            owner_user_id=OWNER,
            saved_search_id=original.saved_search_id,
            existing_non_removed=(original,),
            criteria=SearchCriteria(keyword=KeywordFilter("camera")),
            updated_at=CREATED,
            city_catalog=InMemoryCityCatalog(()),
        )
    )
    assert result.criteria == SavedSearchCriteria(keyword=KeywordFilter("camera"))
    assert original.criteria == SavedSearchCriteria(keyword=KeywordFilter("tent"))


def test_replacement_records_transition_time() -> None:
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(keyword=KeywordFilter("tent")),
        created_at=CREATED,
    )
    later = CREATED + timedelta(hours=1)
    result = asyncio.run(
        prepare_criteria_replacement(
            owner_user_id=OWNER,
            saved_search_id=original.saved_search_id,
            existing_non_removed=(original,),
            criteria=SearchCriteria(keyword=KeywordFilter("camera")),
            updated_at=later,
            city_catalog=InMemoryCityCatalog(()),
        )
    )
    assert result.updated_at == later
    assert result.created_at == CREATED
    assert original.updated_at == CREATED


def test_replacement_rejects_regressing_time() -> None:
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(keyword=KeywordFilter("tent")),
        name=None,
        alerts_enabled=False,
        created_at=CREATED,
        updated_at=CREATED + timedelta(hours=2),
    )
    intermediate = CREATED + timedelta(hours=1)
    with pytest.raises(SavedSearchValidationError):
        asyncio.run(
            prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=original.saved_search_id,
                existing_non_removed=(original,),
                criteria=SearchCriteria(keyword=KeywordFilter("camera")),
                updated_at=intermediate,
                city_catalog=InMemoryCityCatalog(()),
            )
        )


@pytest.mark.parametrize(
    "status",
    [
        pytest.param(CityStatus.RETIRED, id="retired"),
        pytest.param(CityStatus.MERGED, id="merged"),
    ],
)
def test_replacement_rejects_inactive_city(status: CityStatus) -> None:
    target_city = CityId(UUID(int=21))
    active = CityCatalogEntry(CityId(UUID(int=22)), "RO", "New City", "Region")
    inactive = CityCatalogEntry(
        target_city,
        "RO",
        "Old City",
        "Region",
        status=status,
        merged_into_city_id=active.city_id if status is CityStatus.MERGED else None,
    )
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(keyword=KeywordFilter("tent")),
        created_at=CREATED,
    )
    with pytest.raises(InactiveCityError):
        asyncio.run(
            prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=original.saved_search_id,
                existing_non_removed=(original,),
                criteria=SearchCriteria(city_id=target_city),
                updated_at=CREATED,
                city_catalog=InMemoryCityCatalog((active, inactive)),
            )
        )


def test_replacement_rejects_unknown_city() -> None:
    target_city = CityId(UUID(int=21))
    active = CityCatalogEntry(CityId(UUID(int=22)), "RO", "New City", "Region")
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(keyword=KeywordFilter("tent")),
        created_at=CREATED,
    )
    with pytest.raises(UnknownCityError):
        asyncio.run(
            prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=original.saved_search_id,
                existing_non_removed=(original,),
                criteria=SearchCriteria(city_id=target_city),
                updated_at=CREATED,
                city_catalog=InMemoryCityCatalog((active,)),
            )
        )


def test_duplicate_active_place_is_unavailable() -> None:
    first = CityCatalogEntry(CityId(UUID(int=21)), "RO", "City", "Region")
    second = CityCatalogEntry(CityId(UUID(int=22)), "RO", "City", "Region")
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(keyword=KeywordFilter("tent")),
        created_at=CREATED,
    )
    with pytest.raises(SavedSearchUnavailableError):
        asyncio.run(
            prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=original.saved_search_id,
                existing_non_removed=(original,),
                criteria=SearchCriteria(city_id=first.city_id),
                updated_at=CREATED,
                city_catalog=InMemoryCityCatalog((first, second)),
            )
        )


@pytest.mark.parametrize(
    "proposed_status",
    [
        pytest.param(CityStatus.ACTIVE, id="historical-active"),
        pytest.param(CityStatus.RETIRED, id="historical-historical"),
    ],
)
def test_historical_place_conflict_is_unavailable(
    proposed_status: CityStatus,
) -> None:
    old = CityCatalogEntry(
        CityId(UUID(int=21)), "RO", "City", "Region", status=CityStatus.RETIRED
    )
    proposed = CityCatalogEntry(
        CityId(UUID(int=22)), "RO", "City", "Region", status=proposed_status
    )
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(city_id=old.city_id),
        created_at=CREATED,
    )
    with pytest.raises(SavedSearchUnavailableError):
        asyncio.run(
            prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=original.saved_search_id,
                existing_non_removed=(original,),
                criteria=SearchCriteria(city_id=proposed.city_id),
                updated_at=CREATED,
                city_catalog=InMemoryCityCatalog((old, proposed)),
            )
        )


class _SnapshotCatalog:
    def __init__(
        self,
        active: tuple[CityCatalogEntry, ...],
        lookups: dict[CityId, CityCatalogEntry],
    ) -> None:
        self.active = active
        self.lookups = lookups
        self.active_calls = 0
        self.lookup_calls: list[CityId] = []

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        self.lookup_calls.append(city_id)
        return self.lookups.get(city_id)

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        self.active_calls += 1
        return self.active


@pytest.mark.parametrize(
    "case",
    ["metadata", "active-not-listed", "inactive-listed", "absent-listed"],
)
def test_conflicting_catalog_metadata_is_unavailable(case: str) -> None:
    city = CityId(UUID(int=21))
    entry = CityCatalogEntry(city, "RO", "City", "Region")
    active = (entry,)
    lookups = {city: entry}
    if case == "metadata":
        lookups = {city: CityCatalogEntry(city, "RO", "City", "Other Region")}
    elif case == "active-not-listed":
        active = ()
    elif case == "inactive-listed":
        lookups = {
            city: CityCatalogEntry(
                city, "RO", "City", "Region", status=CityStatus.RETIRED
            )
        }
    elif case == "absent-listed":
        lookups = {}
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(keyword=KeywordFilter("tent")),
        created_at=CREATED,
    )
    with pytest.raises(SavedSearchUnavailableError):
        asyncio.run(
            prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=original.saved_search_id,
                existing_non_removed=(original,),
                criteria=SearchCriteria(city_id=city),
                updated_at=CREATED,
                city_catalog=_SnapshotCatalog(active, lookups),
            )
        )


@pytest.mark.parametrize(
    ("old_value", "proposed_value"),
    [
        pytest.param(None, None, id="city-free"),
        pytest.param(21, None, id="old-only"),
        pytest.param(None, 21, id="proposed-only"),
        pytest.param(21, 21, id="same-id"),
        pytest.param(21, 22, id="distinct-homonyms"),
    ],
)
def test_catalog_resolves_distinct_references_once(
    old_value: int | None, proposed_value: int | None
) -> None:
    old_id = CityId(UUID(int=old_value)) if old_value is not None else None
    proposed_id = (
        CityId(UUID(int=proposed_value)) if proposed_value is not None else None
    )
    first = CityCatalogEntry(CityId(UUID(int=21)), "RO", "City", "Region")
    second = CityCatalogEntry(CityId(UUID(int=22)), "RO", "City", "Other Region")
    catalog = _SnapshotCatalog(
        (first, second), {entry.city_id: entry for entry in (first, second)}
    )
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(city_id=old_id),
        created_at=CREATED,
    )
    result = asyncio.run(
        prepare_criteria_replacement(
            owner_user_id=OWNER,
            saved_search_id=original.saved_search_id,
            existing_non_removed=(original,),
            criteria=SearchCriteria(city_id=proposed_id),
            updated_at=CREATED,
            city_catalog=catalog,
        )
    )
    expected = {
        reference for reference in (old_id, proposed_id) if reference is not None
    }
    assert result.criteria.city_id == proposed_id
    assert catalog.active_calls == int(bool(expected))
    assert set(catalog.lookup_calls) == expected
    assert len(catalog.lookup_calls) == len(expected)


@pytest.mark.parametrize(
    "status",
    [
        pytest.param(CityStatus.RETIRED, id="retired"),
        pytest.param(CityStatus.MERGED, id="merged"),
    ],
)
@pytest.mark.parametrize("choose_city", [True, False], ids=["active", "city-free"])
def test_recovery_requires_fresh_opt_in(status: CityStatus, choose_city: bool) -> None:
    active = CityCatalogEntry(CityId(UUID(int=22)), "RO", "New City", "Region")
    old = CityCatalogEntry(
        CityId(UUID(int=21)),
        "RO",
        "Old City",
        "Region",
        status=status,
        merged_into_city_id=active.city_id if status is CityStatus.MERGED else None,
    )
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(city_id=old.city_id),
        name="Original",
        alerts_enabled=True,
        created_at=CREATED,
        updated_at=CREATED,
    )
    proposed_id = active.city_id if choose_city else None
    result = asyncio.run(
        prepare_criteria_replacement(
            owner_user_id=OWNER,
            saved_search_id=original.saved_search_id,
            existing_non_removed=(original,),
            criteria=SearchCriteria(city_id=proposed_id),
            updated_at=CREATED,
            city_catalog=InMemoryCityCatalog((old, active)),
        )
    )
    assert result.criteria.city_id == proposed_id
    assert result.alerts_enabled is False
    assert original.alerts_enabled is True


@pytest.mark.parametrize("choose_city", [True, False], ids=["active", "city-free"])
def test_missing_stored_city_is_unavailable(choose_city: bool) -> None:
    active = CityCatalogEntry(CityId(UUID(int=22)), "RO", "New City", "Region")
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(city_id=CityId(UUID(int=21))),
        name="Original",
        alerts_enabled=True,
        created_at=CREATED,
        updated_at=CREATED,
    )
    proposed_id = active.city_id if choose_city else None
    with pytest.raises(SavedSearchUnavailableError):
        asyncio.run(
            prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=original.saved_search_id,
                existing_non_removed=(original,),
                criteria=SearchCriteria(city_id=proposed_id),
                updated_at=CREATED,
                city_catalog=InMemoryCityCatalog((active,)),
            )
        )


@pytest.mark.parametrize("case", ["unknown", "inactive", "same-missing-id"])
def test_missing_history_precedes_invalid_selection(case: str) -> None:
    old_id = CityId(UUID(int=21))
    proposed_id = old_id if case == "same-missing-id" else CityId(UUID(int=22))
    inactive = CityCatalogEntry(
        proposed_id, "RO", "City", "Region", status=CityStatus.RETIRED
    )
    catalog = _SnapshotCatalog(
        (), {proposed_id: inactive} if case == "inactive" else {}
    )
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(city_id=old_id),
        name=None,
        alerts_enabled=True,
        created_at=CREATED,
        updated_at=CREATED,
    )
    with pytest.raises(SavedSearchUnavailableError):
        asyncio.run(
            prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=original.saved_search_id,
                existing_non_removed=(original,),
                criteria=SearchCriteria(city_id=proposed_id),
                updated_at=CREATED,
                city_catalog=catalog,
            )
        )
    expected = {old_id, proposed_id}
    assert catalog.active_calls == 1
    assert set(catalog.lookup_calls) == expected
    assert len(catalog.lookup_calls) == len(expected)


class _FailingCatalog(_SnapshotCatalog):
    def __init__(self, stage: str, entry: CityCatalogEntry) -> None:
        super().__init__((entry,), {entry.city_id: entry})
        self.stage = stage

    @staticmethod
    def _fail() -> NoReturn:
        error = RuntimeError("synthetic catalog diagnostic")
        error.add_note("synthetic detail")
        raise error from ValueError("synthetic underlying error")

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        if self.stage == "lookup":
            self._fail()
        return await super().get_by_id(city_id)

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        if self.stage == "active-list":
            self._fail()
        return await super().list_active(country_code=country_code, query=query)


@pytest.mark.parametrize("stage", ["active-list", "lookup"])
def test_catalog_failure_is_sanitized(
    stage: str, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = CityCatalogEntry(CityId(UUID(int=21)), "RO", "City", "Region")
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(keyword=KeywordFilter("tent")),
        created_at=CREATED,
    )
    before = replace(original)
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=original.saved_search_id,
                existing_non_removed=(original,),
                criteria=SearchCriteria(city_id=entry.city_id),
                updated_at=CREATED,
                city_catalog=_FailingCatalog(stage, entry),
            )
        )
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())
    assert original == before
    output = capsys.readouterr()
    assert "synthetic" not in str(caught.value) + caplog.text + output.out + output.err


class _CancellingCatalog(_SnapshotCatalog):
    def __init__(
        self, stage: str, entry: CityCatalogEntry, error: asyncio.CancelledError
    ) -> None:
        super().__init__((entry,), {entry.city_id: entry})
        self.stage = stage
        self.error = error

    def _cancel(self) -> NoReturn:
        try:
            raise RuntimeError("synthetic context marker")
        except RuntimeError as context:
            raise self.error from context

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        if self.stage == "lookup":
            self._cancel()
        return await super().get_by_id(city_id)

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        if self.stage == "active-list":
            self._cancel()
        return await super().list_active(country_code=country_code, query=query)


@pytest.mark.parametrize("stage", ["active-list", "lookup"])
def test_catalog_cancellation_preserves_identity_and_privacy(
    stage: str, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = CityCatalogEntry(CityId(UUID(int=21)), "RO", "City", "Region")
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(keyword=KeywordFilter("tent")),
        created_at=CREATED,
    )
    before = replace(original)
    error = asyncio.CancelledError("synthetic cancellation argument")
    error.add_note("synthetic cancellation note")

    async def run() -> None:
        with pytest.raises(asyncio.CancelledError) as caught:
            await prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=original.saved_search_id,
                existing_non_removed=(original,),
                criteria=SearchCriteria(city_id=entry.city_id),
                updated_at=CREATED,
                city_catalog=_CancellingCatalog(stage, entry, error),
            )
        assert caught.value is error
        assert caught.value.args == ()
        assert not getattr(caught.value, "__notes__", ())
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None

    asyncio.run(run())
    assert original == before
    output = capsys.readouterr()
    assert "synthetic" not in str(error) + caplog.text + output.out + output.err


@pytest.mark.parametrize("alerts", [False, True], ids=["off", "on"])
@pytest.mark.parametrize("target_first", [False, True], ids=["last", "first"])
def test_full_quota_edit_preserves_normalized_filters_and_identity(
    alerts: bool, target_first: bool
) -> None:
    city = CityCatalogEntry(CityId(UUID(int=21)), "RO", "City", "Region")
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(keyword=KeywordFilter("tent")),
        name="Original",
        alerts_enabled=alerts,
        created_at=CREATED,
        updated_at=CREATED,
    )
    peers = tuple(
        SavedSearch.create(
            saved_search_id=SavedSearchId(UUID(int=i)),
            owner_user_id=OWNER,
            criteria=SearchCriteria(keyword=KeywordFilter(f"equipment {i}")),
            created_at=CREATED,
        )
        for i in range(30, 39)
    )
    records = (original, *peers) if target_first else (*peers, original)
    before = tuple(replace(record) for record in records)
    requested = SearchCriteria(
        city_id=city.city_id,
        keyword=KeywordFilter("  Weekend CAMERA camera "),
        price=PriceFilter(
            Currency.EUR, RentalPeriodUnit.DAY, Decimal("0"), Decimal("5")
        ),
    )
    when = CREATED + timedelta(hours=1)
    result = asyncio.run(
        prepare_criteria_replacement(
            owner_user_id=UserId(UUID(int=OWNER.value.int)),
            saved_search_id=SavedSearchId(UUID(int=original.saved_search_id.value.int)),
            existing_non_removed=records,
            criteria=requested,
            updated_at=when,
            city_catalog=InMemoryCityCatalog((city,)),
        )
    )
    assert result is not original
    assert result == replace(
        original,
        criteria=SavedSearchCriteria(
            city_id=city.city_id,
            keyword=KeywordFilter("weekend camera"),
            price=PriceFilter(
                Currency.EUR, RentalPeriodUnit.DAY, Decimal("0"), Decimal("5")
            ),
        ),
        updated_at=when,
    )
    assert validate_stored_record(result) is result
    assert records == before


@pytest.mark.parametrize(
    ("peer_price", "replacement_price"),
    [
        pytest.param(None, None, id="self-filterless"),
        pytest.param(
            PriceFilter(Currency.EUR, RentalPeriodUnit.DAY),
            PriceFilter(Currency.USD, RentalPeriodUnit.DAY),
            id="currency",
        ),
        pytest.param(
            PriceFilter(Currency.EUR, RentalPeriodUnit.DAY),
            PriceFilter(Currency.EUR, RentalPeriodUnit.HOUR),
            id="period",
        ),
        pytest.param(
            PriceFilter(Currency.EUR, RentalPeriodUnit.DAY),
            PriceFilter(Currency.EUR, RentalPeriodUnit.DAY, min_amount=Decimal("0")),
            id="zero-min",
        ),
        pytest.param(
            PriceFilter(Currency.EUR, RentalPeriodUnit.DAY),
            PriceFilter(Currency.EUR, RentalPeriodUnit.DAY, max_amount=Decimal("0")),
            id="zero-max",
        ),
        pytest.param(
            PriceFilter(Currency.EUR, RentalPeriodUnit.DAY), None, id="filterless"
        ),
    ],
)
def test_candidate_preserves_distinct_predicates(
    peer_price: PriceFilter | None, replacement_price: PriceFilter | None
) -> None:
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria()
        if peer_price is None
        else SearchCriteria(keyword=KeywordFilter("tent")),
        created_at=CREATED,
    )
    peer = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=12)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(keyword=KeywordFilter("peer"))
        if peer_price is None
        else SearchCriteria(price=peer_price),
        created_at=CREATED,
    )
    records = (peer, original)
    before = tuple(replace(record) for record in records)
    catalog = _SnapshotCatalog((), {})
    result = asyncio.run(
        prepare_criteria_replacement(
            owner_user_id=OWNER,
            saved_search_id=original.saved_search_id,
            existing_non_removed=records,
            criteria=SearchCriteria(price=replacement_price),
            updated_at=CREATED,
            city_catalog=catalog,
        )
    )
    assert result.criteria == SavedSearchCriteria(price=replacement_price)
    assert validate_stored_record(result) is result
    assert records == before
    assert catalog.active_calls == 0
    assert not catalog.lookup_calls


@pytest.mark.parametrize(
    "case",
    [
        "missing-target",
        "foreign-record",
        "duplicate-peer",
        "duplicate-id",
        "removed",
        "bad-criteria",
        "radius",
        "naive-time",
        "offset-time",
    ],
)
def test_invalid_structural_gate_never_reads_catalog(case: str) -> None:
    city = CityCatalogEntry(CityId(UUID(int=21)), "RO", "City", "Region")
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(keyword=KeywordFilter("tent")),
        created_at=CREATED,
    )
    peer = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=12)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(city_id=city.city_id),
        created_at=CREATED,
    )
    records = (original,)
    target = original.saved_search_id
    requested = SearchCriteria(city_id=city.city_id)
    when = CREATED
    expected: type[Exception] = SavedSearchValidationError
    if case == "missing-target":
        target = SavedSearchId(UUID(int=999))
        expected = SavedSearchNotFoundError
    elif case == "foreign-record":
        records = (original, replace(peer, owner_user_id=UserId(UUID(int=2))))
    elif case == "duplicate-peer":
        records = (original, peer)
        expected = DuplicateSavedSearchError
    elif case == "duplicate-id":
        records = (original, replace(peer, saved_search_id=target))
    elif case == "removed":
        records = (original.remove(owner_user_id=OWNER, removed_at=CREATED),)
    elif case == "bad-criteria":
        requested = cast(SearchCriteria, None)
    elif case == "radius":
        requested = SearchCriteria(
            radius=RadiusFilter(GeoPoint(Decimal("0"), Decimal("0")), 5)
        )
        expected = SavedSearchRadiusNotAuthorizedError
    elif case == "naive-time":
        when = CREATED.replace(tzinfo=None)
    elif case == "offset-time":
        when = CREATED.astimezone(timezone(timedelta(hours=1)))
    before = tuple(replace(record) for record in records)
    catalog = _SnapshotCatalog((city,), {city.city_id: city})
    with pytest.raises(expected):
        asyncio.run(
            prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=target,
                existing_non_removed=records,
                criteria=requested,
                updated_at=when,
                city_catalog=catalog,
            )
        )
    assert catalog.active_calls == 0
    assert not catalog.lookup_calls
    assert records == before


@pytest.mark.parametrize("status", [CityStatus.RETIRED, CityStatus.MERGED])
def test_same_inactive_reference_remains_selection_error(status: CityStatus) -> None:
    active = CityCatalogEntry(CityId(UUID(int=22)), "RO", "New City", "Region")
    old = CityCatalogEntry(
        CityId(UUID(int=21)),
        "RO",
        "Old City",
        "Region",
        status=status,
        merged_into_city_id=active.city_id if status is CityStatus.MERGED else None,
    )
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(city_id=old.city_id),
        created_at=CREATED,
    )
    before = replace(original)
    catalog = _SnapshotCatalog((active,), {old.city_id: old, active.city_id: active})
    with pytest.raises(InactiveCityError):
        asyncio.run(
            prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=original.saved_search_id,
                existing_non_removed=(original,),
                criteria=SearchCriteria(
                    city_id=CityId(UUID(int=old.city_id.value.int))
                ),
                updated_at=CREATED,
                city_catalog=catalog,
            )
        )
    assert catalog.lookup_calls == [old.city_id]
    assert original == before


def test_known_history_unknown_selection_remains_selection_error() -> None:
    old = CityCatalogEntry(CityId(UUID(int=21)), "RO", "City", "Region")
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=11)),
        owner_user_id=OWNER,
        criteria=SearchCriteria(city_id=old.city_id),
        created_at=CREATED,
    )
    before = replace(original)
    catalog = _SnapshotCatalog((old,), {old.city_id: old})
    unknown = CityId(UUID(int=22))
    with pytest.raises(UnknownCityError):
        asyncio.run(
            prepare_criteria_replacement(
                owner_user_id=OWNER,
                saved_search_id=original.saved_search_id,
                existing_non_removed=(original,),
                criteria=SearchCriteria(city_id=unknown),
                updated_at=CREATED,
                city_catalog=catalog,
            )
        )
    assert set(catalog.lookup_calls) == {old.city_id, unknown}
    assert len(catalog.lookup_calls) == 2
    assert original == before
