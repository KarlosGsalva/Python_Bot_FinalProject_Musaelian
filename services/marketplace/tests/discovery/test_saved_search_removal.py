"""Domain behavior of logical removal for non-coordinate saved searches."""

import asyncio
import time
from collections.abc import Callable
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.application.saved_search_ports import (
    SavedSearchUnitOfWork,
    SavedSearchView,
)
from marketplace.discovery.application.saved_search_validation import (
    validate_stored_record,
)
from marketplace.discovery.domain.criteria import KeywordFilter, PriceFilter
from marketplace.discovery.domain.location import CityCatalogEntry, CityId, CityStatus
from marketplace.discovery.domain.saved_search import (
    DuplicateSavedSearchError,
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchQuotaExceededError,
    SavedSearchValidationError,
    SavedSearchValidity,
    check_owner_creation_invariants,
)
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.money import Currency, RentalPeriodUnit


def test_remove_preserves_owned_search() -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    removed_at = created + timedelta(minutes=5)
    active = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=created,
        name="  Camera gear  ",
    )
    before = replace(active)

    removed = active.remove(owner_user_id=owner, removed_at=removed_at)

    assert removed.removed_at == removed_at
    assert removed.is_removed
    assert removed.updated_at == removed_at
    assert removed.alerts_enabled is False
    assert removed is not active
    assert removed.saved_search_id == before.saved_search_id
    assert removed.owner_user_id == owner
    assert removed.created_at == created
    assert removed.name == before.name == "Camera gear"
    assert removed.criteria == before.criteria
    assert removed.canonical_key == before.canonical_key
    assert active == before


def test_remove_disables_opted_in_alerts_without_changing_criteria() -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    updated = created + timedelta(minutes=1)
    removed_at = updated + timedelta(minutes=1)
    criteria = SavedSearchCriteria(
        keyword=KeywordFilter("camera tripod"),
        city_id=CityId(UUID(int=3)),
        price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, max_amount=Decimal("0")),
    )
    active = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=criteria,
        name=None,
        alerts_enabled=True,
        created_at=created,
        updated_at=updated,
    )
    before = replace(active)

    removed = active.remove(owner_user_id=owner, removed_at=removed_at)

    assert removed.is_removed
    assert removed.removed_at == removed.updated_at == removed_at
    assert removed.alerts_enabled is False
    assert removed is not active
    assert removed.criteria == criteria
    assert removed.canonical_key == before.canonical_key
    assert removed.saved_search_id == before.saved_search_id
    assert removed.owner_user_id == owner
    assert removed.name is None
    assert removed.created_at == created
    assert active == before
    assert active.alerts_enabled is True


class _OwnerSubclass(UserId):
    pass


class _UuidSubclass(UUID):
    pass


class _EqualityBypass:
    def __eq__(self, other: object) -> bool:
        return True


def _forged_owner(value: object) -> UserId:
    forged = object.__new__(UserId)
    object.__setattr__(forged, "value", value)
    return forged


def _malformed_owner(case: str) -> object:
    if case == "foreign":
        return UserId(UUID(int=999))
    if case == "raw-uuid":
        return UUID(int=1)
    if case == "raw-equality":
        return _EqualityBypass()
    if case == "owner-subclass":
        return _OwnerSubclass(UUID(int=1))
    if case == "missing-value":
        return object.__new__(UserId)
    if case == "wrapped-equality":
        return _forged_owner(_EqualityBypass())
    if case == "wrapped-private-string":
        return _forged_owner("private-owner-marker")
    if case == "wrapped-uuid-subclass":
        return _forged_owner(_UuidSubclass(int=1))
    return _forged_owner(_malformed_uuid(case))


def _malformed_uuid(case: str) -> UUID:
    raw = object.__new__(UUID)
    invalid_values = {
        "uuid-bool": True,
        "uuid-negative": -1,
        "uuid-overflow": 1 << 128,
        "uuid-string": "private-uuid-marker",
    }
    if case != "uuid-missing-int":
        object.__setattr__(raw, "int", invalid_values[case])
    return raw


def _assert_private_owner_failure(
    active: SavedSearch, owner: object, removed_at: datetime
) -> None:
    original_owner = active.owner_user_id
    original_id = active.saved_search_id
    original_name = active.name
    original_criteria = active.criteria
    original_created_at = active.created_at
    original_key = active.canonical_key
    original_updated_at = active.updated_at

    with pytest.raises(SavedSearchValidationError) as error:
        active.remove(owner_user_id=cast(UserId, owner), removed_at=removed_at)

    for private_value in (
        "private-owner-marker",
        "private-uuid-marker",
        "Sensitive-label",
        "sensitive-keyword",
        str(UUID(int=1)),
        str(UUID(int=2)),
        str(UUID(int=999)),
    ):
        assert private_value not in str(error.value)
    assert active.owner_user_id is original_owner
    assert active.saved_search_id == original_id
    assert active.name == original_name
    assert active.criteria == original_criteria
    assert active.created_at == original_created_at
    assert active.canonical_key == original_key
    assert active.updated_at == original_updated_at
    assert active.removed_at is None
    assert active.alerts_enabled is True


def _active_private_search(owner: UserId, created: datetime) -> SavedSearch:
    return SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("sensitive-keyword")),
        name="Sensitive-label",
        alerts_enabled=True,
        created_at=created,
        updated_at=created,
    )


@pytest.mark.parametrize(
    "case",
    (
        "foreign",
        "raw-uuid",
        "raw-equality",
        "owner-subclass",
        "missing-value",
        "wrapped-equality",
        "wrapped-private-string",
        "wrapped-uuid-subclass",
        "uuid-bool",
        "uuid-negative",
        "uuid-overflow",
        "uuid-string",
        "uuid-missing-int",
    ),
)
def test_remove_rejects_noncanonical_or_foreign_owner(case: str) -> None:
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    active = _active_private_search(UserId(UUID(int=1)), created)
    _assert_private_owner_failure(
        active, _malformed_owner(case), created + timedelta(minutes=1)
    )


@pytest.mark.parametrize(
    "case",
    (
        "missing-value",
        "wrapped-equality",
        "wrapped-private-string",
        "wrapped-uuid-subclass",
        "uuid-bool",
        "uuid-negative",
        "uuid-overflow",
        "uuid-string",
        "uuid-missing-int",
    ),
)
def test_remove_rejects_forged_stored_owner(case: str) -> None:
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    active = _active_private_search(cast(UserId, _malformed_owner(case)), created)
    _assert_private_owner_failure(
        active, UserId(UUID(int=1)), created + timedelta(minutes=1)
    )


@pytest.mark.parametrize("case", ("uuid-negative", "uuid-overflow"))
def test_remove_rejects_matching_out_of_range_uuids(case: str) -> None:
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    stored = _forged_owner(_malformed_uuid(case))
    supplied = _forged_owner(_malformed_uuid(case))
    assert supplied is not stored
    assert stored.value is not supplied.value
    # Owner equality alone would accept the two equally malformed identities.
    assert supplied == stored
    expected_raw = -1 if case == "uuid-negative" else 1 << 128
    assert stored.value.int == supplied.value.int == expected_raw
    active = _active_private_search(stored, created)

    _assert_private_owner_failure(active, supplied, created + timedelta(minutes=1))


def test_remove_accepts_equivalent_independently_constructed_owner() -> None:
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    stored = UserId(UUID(int=1))
    supplied = UserId(UUID(int=1))
    assert supplied is not stored
    assert supplied.value is not stored.value
    assert supplied == stored
    active = _active_private_search(stored, created)
    before = replace(active)

    removed_at = created + timedelta(minutes=1)
    removed = active.remove(owner_user_id=supplied, removed_at=removed_at)

    assert removed is not active
    assert removed.owner_user_id is stored
    assert removed.updated_at == removed.removed_at == removed_at
    assert removed.alerts_enabled is False
    assert active == before


@pytest.mark.parametrize("repeat_minutes", (0, 5))
def test_remove_rejects_repeated_removal(repeat_minutes: int) -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    active = _active_private_search(owner, created)
    first_time = created + timedelta(minutes=1)
    removed = active.remove(owner_user_id=owner, removed_at=first_time)
    before = replace(removed)

    with pytest.raises(SavedSearchValidationError) as error:
        removed.remove(
            owner_user_id=owner,
            removed_at=first_time + timedelta(minutes=repeat_minutes),
        )

    assert "Sensitive-label" not in str(error.value)
    assert "sensitive-keyword" not in str(error.value)
    assert str(owner.value) not in str(error.value)
    assert removed == before
    assert removed.removed_at == removed.updated_at == first_time
    assert removed.alerts_enabled is False


class _TimestampSubclass(datetime):
    pass


class _MalformedOffset(tzinfo):
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        if self.mode == "second-call-none" and self.calls == 2:
            return None
        if self.mode == "raises" or (
            self.mode == "second-call-raises" and self.calls == 2
        ):
            raise RuntimeError("private-timezone-marker")
        if self.mode == "wrong-type":
            return cast(timedelta, "private-timezone-marker")
        if self.mode == "alternating" and self.calls % 2 == 0:
            return timedelta(hours=1)
        if self.mode == "third-call-changes" and self.calls >= 3:
            return timedelta(hours=1)
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "test-offset"


def _active_with_update() -> SavedSearch:
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    return replace(
        _active_private_search(UserId(UUID(int=1)), created),
        updated_at=created + timedelta(minutes=5),
    )


def _assert_remove_time_rejected(active: SavedSearch, value: object) -> None:
    before = replace(active)
    caught: Exception | None = None
    try:
        active.remove(
            owner_user_id=active.owner_user_id, removed_at=cast(datetime, value)
        )
    except Exception as error:
        caught = error

    assert type(caught) is SavedSearchValidationError
    assert "private-timezone-marker" not in str(caught)
    assert "Sensitive-label" not in str(caught)
    assert "sensitive-keyword" not in str(caught)
    assert str(active.owner_user_id.value) not in str(caught)
    assert str(active.saved_search_id.value) not in str(caught)
    assert active == before


@pytest.mark.parametrize("case", ("naive", "offset", "none", "text", "before-created"))
def test_remove_rejects_already_invalid_timestamps(case: str) -> None:
    active = _active_with_update()
    later = active.updated_at + timedelta(hours=2)
    values: dict[str, object] = {
        "naive": later.replace(tzinfo=None),
        "offset": later.replace(tzinfo=timezone(timedelta(hours=2))),
        "none": None,
        "text": "private-timezone-marker",
        "before-created": active.created_at - timedelta(seconds=1),
    }
    _assert_remove_time_rejected(active, values[case])


@pytest.mark.parametrize("use_named_timezone", (False, True))
def test_remove_accepts_equal_time_with_canonical_utc(use_named_timezone: bool) -> None:
    active = _active_with_update()
    value = active.updated_at
    if use_named_timezone:
        value = value.replace(tzinfo=timezone(timedelta(0), "named-zero"))

    removed = active.remove(owner_user_id=active.owner_user_id, removed_at=value)

    assert removed.updated_at == removed.removed_at == active.updated_at
    assert removed.updated_at.tzinfo is UTC
    assert removed.removed_at is not None
    assert removed.removed_at.tzinfo is UTC
    assert active.removed_at is None


@pytest.mark.parametrize(
    "case",
    (
        "before-updated",
        "datetime-subclass",
        "raises",
        "second-call-raises",
        "wrong-type",
        "alternating",
    ),
)
def test_remove_rejects_regressing_or_malformed_timestamp(case: str) -> None:
    active = _active_with_update()
    later = active.updated_at + timedelta(hours=2)
    if case == "before-updated":
        value = active.updated_at - timedelta(seconds=1)
    elif case == "datetime-subclass":
        value = _TimestampSubclass.fromtimestamp(later.timestamp(), UTC)
    else:
        value = later.replace(tzinfo=_MalformedOffset(case))
    _assert_remove_time_rejected(active, value)


def test_remove_rejects_timezone_becoming_naive_in_local_utc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = _active_with_update()
    stateful_timezone = _MalformedOffset("second-call-none")
    value = (active.updated_at + timedelta(hours=2)).replace(tzinfo=stateful_timezone)
    try:
        with monkeypatch.context() as context:
            context.setenv("TZ", "UTC0")
            time.tzset()
            assert datetime(2026, 12, 31, 12).astimezone().utcoffset() == timedelta(0)
            _assert_remove_time_rejected(active, value)
            assert stateful_timezone.calls == 2
    finally:
        time.tzset()


def test_remove_rejects_reconstructed_invalid_calendar_day() -> None:
    active = _active_with_update()
    # CPython's pickle reconstruction accepts this invalid December day.
    reconstruct = cast(Callable[[bytes, timezone], datetime], datetime)
    malformed = reconstruct(bytes((7, 234, 12, 32, 14, 5, 0, 0, 0, 0)), UTC)
    assert type(malformed) is datetime
    assert malformed.tzinfo is UTC
    assert (malformed.year, malformed.month, malformed.day) == (2026, 12, 32)

    _assert_remove_time_rejected(active, malformed)


def test_remove_normalizes_timezone_once_before_reconstruction() -> None:
    active = _active_with_update()
    expected = active.updated_at + timedelta(hours=2)
    stateful_timezone = _MalformedOffset("third-call-changes")
    value = expected.replace(tzinfo=stateful_timezone)

    removed: SavedSearch | None = None
    try:
        removed = active.remove(owner_user_id=active.owner_user_id, removed_at=value)
    except SavedSearchValidationError:
        pass

    assert removed is not None
    assert removed.updated_at == removed.removed_at == expected
    assert removed.updated_at.tzinfo is UTC
    assert removed.removed_at is not None and removed.removed_at.tzinfo is UTC
    assert stateful_timezone.calls == 2
    assert active.removed_at is None


@pytest.mark.parametrize("status", (CityStatus.RETIRED, CityStatus.MERGED))
def test_remove_invalidated_search_preserves_city_and_stored_record(
    status: CityStatus,
) -> None:
    city = CityCatalogEntry(
        CityId(UUID(int=4)),
        "RU",
        "Old city",
        "Region",
        status=status,
        merged_into_city_id=CityId(UUID(int=5))
        if status is CityStatus.MERGED
        else None,
    )
    active = replace(
        _active_with_update(),
        criteria=SavedSearchCriteria(
            keyword=KeywordFilter("camera tripod"),
            city_id=city.city_id,
            price=PriceFilter(
                Currency.RUB, RentalPeriodUnit.DAY, min_amount=Decimal("0")
            ),
        ),
    )
    view = SavedSearchView.from_saved_search(
        active, validity=SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE
    )
    assert view.validity is SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE
    before = replace(active)

    removed_at = active.updated_at + timedelta(minutes=1)
    removed = active.remove(owner_user_id=active.owner_user_id, removed_at=removed_at)

    assert validate_stored_record(removed) is removed
    assert removed.criteria == before.criteria
    assert removed.criteria.city_id == city.city_id
    assert removed.canonical_key == before.canonical_key
    assert removed.name == before.name
    assert removed.alerts_enabled is False
    assert active == before
    with pytest.raises(
        SavedSearchValidationError, match="Removed saved search cannot be viewed"
    ):
        SavedSearchView.from_saved_search(
            removed, validity=SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE
        )
    for attr in ("removed_at", "updated_at"):
        with pytest.raises(FrozenInstanceError):
            setattr(removed, attr, None)


def test_transition_releases_quota_and_duplicate_slot_in_actual_active_set() -> None:
    owner = UserId(UUID(int=11))
    foreign_owner = UserId(UUID(int=12))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)

    def saved(number: int, user: UserId, keyword: str) -> SavedSearch:
        return SavedSearch.create(
            saved_search_id=SavedSearchId(UUID(int=number)),
            owner_user_id=user,
            criteria=SavedSearchCriteria(keyword=KeywordFilter(keyword)),
            created_at=created,
        )

    nine = tuple(saved(i, owner, f"item {i}") for i in range(1, 10))
    original = saved(10, owner, "camera")
    recreated = saved(20, owner, "camera")
    distinct = saved(21, owner, "different")
    foreign = saved(30, foreign_owner, "camera")
    removed = original.remove(
        owner_user_id=owner, removed_at=created + timedelta(minutes=1)
    )
    assert validate_stored_record(removed) is removed
    assert recreated.saved_search_id != removed.saved_search_id
    assert recreated.canonical_key == removed.canonical_key

    exports = run_path(str(Path(__file__).with_name("in_memory.py")))
    make_store = cast(Callable[..., object], exports["InMemorySavedSearchStore"])
    make_uow = cast(
        Callable[[object], SavedSearchUnitOfWork],
        exports["InMemorySavedSearchUnitOfWork"],
    )

    async def active_set(records: tuple[SavedSearch, ...]) -> tuple[SavedSearch, ...]:
        store = make_store(
            saved_searches={rec.saved_search_id: rec for rec in records},
        )
        async with make_uow(store) as uow:
            assert await uow.saved_searches.list_active_by_owner(foreign_owner) == (
                foreign,
            )
            assert (
                await uow.saved_searches.get_by_id(original.saved_search_id)
                == records[-2]
            )
            return await uow.saved_searches.list_active_by_owner(owner)

    before = asyncio.run(active_set((*nine, original, foreign)))
    assert before == (*nine, original)
    with pytest.raises(DuplicateSavedSearchError):
        check_owner_creation_invariants(owner, before, recreated)
    with pytest.raises(SavedSearchQuotaExceededError):
        check_owner_creation_invariants(owner, before, distinct)

    after = asyncio.run(active_set((*nine, removed, foreign)))
    assert after == nine
    assert removed not in after
    check_owner_creation_invariants(owner, after, recreated)
    with pytest.raises(SavedSearchQuotaExceededError):
        check_owner_creation_invariants(owner, (*after, recreated), distinct)
    assert original.is_removed is False
    assert foreign.is_removed is False


def test_restore_preserves_historical_timestamp_semantics() -> None:
    active = _active_with_update()
    historical_removal = active.created_at + timedelta(minutes=1)
    restored = SavedSearch.restore(
        saved_search_id=active.saved_search_id,
        owner_user_id=active.owner_user_id,
        criteria=active.criteria,
        name=active.name,
        alerts_enabled=False,
        created_at=active.created_at,
        updated_at=active.updated_at,
        removed_at=historical_removal,
    )
    assert restored.is_removed
    assert restored.removed_at == historical_removal < restored.updated_at
    assert validate_stored_record(restored) is restored
