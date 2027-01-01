"""Domain behavior for opting in to saved-search alerts."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.application.saved_search_ports import SavedSearchView
from marketplace.discovery.application.saved_search_validation import (
    validate_stored_record,
)
from marketplace.discovery.domain.criteria import KeywordFilter, PriceFilter
from marketplace.discovery.domain.location import CityId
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


def test_opt_in_enables_owned_valid_search() -> None:
    owner = UserId(UUID(int=1))
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=now,
    )
    assert original.alerts_enabled is False

    result = original.opt_in_to_alerts(
        owner_user_id=owner,
        validity=SavedSearchValidity.VALID,
        operation_authorized=True,
        updated_at=now,
    )

    assert result.alerts_enabled is True
    assert original.alerts_enabled is False


_CREATED = datetime(2026, 12, 31, 12, tzinfo=UTC)
_UPDATED = _CREATED + timedelta(minutes=5)
_OWNER = UserId(UUID(int=1))


def _criteria(city: int = 12) -> SavedSearchCriteria:
    return SavedSearchCriteria(
        keyword=KeywordFilter("synthetic-keyword"),
        city_id=CityId(UUID(int=city)),
        price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, max_amount=Decimal("0")),
    )


def _record(alerts_enabled: bool, owner: UserId = _OWNER) -> SavedSearch:
    return SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=_criteria(),
        name="synthetic-name",
        alerts_enabled=alerts_enabled,
        created_at=_CREATED,
        updated_at=_UPDATED,
    )


def _assert_rejected(
    record: SavedSearch,
    *,
    owner: object = _OWNER,
    validity: object = SavedSearchValidity.VALID,
    authorized: object = True,
    updated_at: object = _UPDATED,
) -> None:
    before = replace(record)
    try:
        with pytest.raises(SavedSearchValidationError) as error:
            record.opt_in_to_alerts(
                owner_user_id=cast(UserId, owner),
                validity=cast(SavedSearchValidity, validity),
                operation_authorized=cast(bool, authorized),
                updated_at=cast(datetime, updated_at),
            )
        for private in (
            "synthetic-name",
            "synthetic-keyword",
            "synthetic-timezone-marker",
            str(record.owner_user_id.value),
            str(record.saved_search_id.value),
            str(UUID(int=3)),
            str(UUID(int=12)),
        ):
            assert private not in str(error.value)
    finally:
        assert record == before


class DerivedOwner(UserId):
    """Ordinary owner subtype."""


class DerivedUUID(UUID):
    """Ordinary UUID subtype."""


@pytest.mark.parametrize("alerts_enabled", [False, True])
@pytest.mark.parametrize(
    "owner",
    [
        pytest.param(UserId(UUID(int=3)), id="different-owner"),
        pytest.param(None, id="absent"),
        pytest.param("not-an-owner-id", id="wrong-type"),
        pytest.param(DerivedOwner(UUID(int=1)), id="owner-subclass"),
        pytest.param(UserId(DerivedUUID(int=1)), id="uuid-subclass"),
    ],
)
def test_opt_in_rejects_foreign_or_malformed_owner(
    alerts_enabled: bool, owner: object
) -> None:
    _assert_rejected(_record(alerts_enabled), owner=owner)


@pytest.mark.parametrize("alerts_enabled", [False, True])
def test_opt_in_rejects_malformed_stored_owner(alerts_enabled: bool) -> None:
    record = _record(alerts_enabled, owner=UserId(DerivedUUID(int=1)))
    _assert_rejected(record)


@pytest.mark.parametrize("alerts_enabled", [False, True])
@pytest.mark.parametrize(
    "validity",
    [
        pytest.param(
            SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE, id="invalidated"
        ),
        pytest.param(None, id="absent"),
        pytest.param("VALID", id="string"),
        pytest.param(True, id="boolean"),
    ],
)
def test_opt_in_rejects_invalidated_or_unknown_validity(
    alerts_enabled: bool, validity: object
) -> None:
    _assert_rejected(_record(alerts_enabled), validity=validity)


@pytest.mark.parametrize("alerts_enabled", [False, True])
@pytest.mark.parametrize(
    "authorized",
    [
        pytest.param(False, id="denied"),
        pytest.param(None, id="absent"),
        pytest.param(1, id="integer"),
        pytest.param("yes", id="string"),
    ],
)
def test_opt_in_requires_affirmative_authorization(
    alerts_enabled: bool, authorized: object
) -> None:
    _assert_rejected(_record(alerts_enabled), authorized=authorized)


class DerivedTimestamp(datetime):
    """Ordinary datetime subtype."""


@pytest.mark.parametrize("alerts_enabled", [False, True])
@pytest.mark.parametrize(
    "requested",
    [
        pytest.param(_UPDATED.replace(tzinfo=None), id="naive"),
        pytest.param(
            _UPDATED.replace(tzinfo=timezone(timedelta(hours=1))), id="nonzero-offset"
        ),
        pytest.param(None, id="absent"),
        pytest.param("not-a-timestamp", id="wrong-type"),
        pytest.param(
            DerivedTimestamp(2026, 12, 31, 12, 6, tzinfo=UTC), id="datetime-subclass"
        ),
    ],
)
def test_opt_in_rejects_invalid_transition_time(
    alerts_enabled: bool, requested: object
) -> None:
    _assert_rejected(_record(alerts_enabled), updated_at=requested)


class InvalidTimezone(tzinfo):
    """Synthetic timezone returning invalid or inconsistent offsets."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        if self.mode == "raises":
            raise ValueError("synthetic-timezone-marker")
        if self.mode == "wrong-type":
            return cast(timedelta, "synthetic-timezone-marker")
        if self.mode == "inconsistent" and self.calls > 1:
            return timedelta(hours=1)
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "synthetic"


@pytest.mark.parametrize("alerts_enabled", [False, True])
@pytest.mark.parametrize("mode", ["raises", "inconsistent", "wrong-type"])
def test_opt_in_rejects_malformed_timezone(alerts_enabled: bool, mode: str) -> None:
    requested = _UPDATED.replace(tzinfo=InvalidTimezone(mode))
    _assert_rejected(_record(alerts_enabled), updated_at=requested)


@pytest.mark.parametrize("alerts_enabled", [False, True])
def test_opt_in_rejects_regressing_timestamp(alerts_enabled: bool) -> None:
    _assert_rejected(
        _record(alerts_enabled), updated_at=_CREATED + timedelta(minutes=1)
    )


@pytest.mark.parametrize("prior_alerts", [False, True])
def test_opt_in_rejects_removed_search(prior_alerts: bool) -> None:
    record = _record(prior_alerts).remove(owner_user_id=_OWNER, removed_at=_UPDATED)
    assert record.is_removed
    assert record.alerts_enabled is False
    _assert_rejected(record)


def test_restoration_rejects_enabled_removed_record() -> None:
    removed = _record(False).remove(owner_user_id=_OWNER, removed_at=_UPDATED)
    with pytest.raises(SavedSearchValidationError):
        replace(removed, alerts_enabled=True)


@pytest.mark.parametrize("tz", [UTC, timezone(timedelta(0), "zero")])
def test_opt_in_records_transition_time(tz: timezone) -> None:
    record = _record(False)
    requested = (_UPDATED + timedelta(minutes=1, microseconds=123)).replace(tzinfo=tz)
    before = replace(record)
    result = record.opt_in_to_alerts(
        owner_user_id=UserId(UUID(int=1)),
        validity=SavedSearchValidity.VALID,
        operation_authorized=True,
        updated_at=requested,
    )
    assert result.updated_at == requested
    assert result.updated_at.tzinfo is UTC
    assert result.updated_at.microsecond == 123
    assert result.alerts_enabled is True
    assert record == before


@pytest.mark.parametrize("delay", [timedelta(0), timedelta(minutes=1)])
def test_repeated_opt_in_preserves_state(delay: timedelta) -> None:
    record = _record(True)
    before = replace(record)
    result = record.opt_in_to_alerts(
        owner_user_id=UserId(UUID(int=1)),
        validity=SavedSearchValidity.VALID,
        operation_authorized=True,
        updated_at=_UPDATED + delay,
    )
    assert result == before
    assert record == before


@pytest.mark.parametrize("name", [None, "Camera gear"])
@pytest.mark.parametrize("combined", [False, True])
def test_opt_in_preserves_record_and_read_contract(
    name: str | None, combined: bool
) -> None:
    criteria = _criteria() if combined else SavedSearchCriteria()
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=_OWNER,
        criteria=criteria,
        name=name,
        created_at=_CREATED,
    )
    before = replace(original)
    another = replace(original, saved_search_id=SavedSearchId(UUID(int=3)))
    other_before = replace(another)
    result = original.opt_in_to_alerts(
        owner_user_id=UserId(UUID(int=1)),
        validity=SavedSearchValidity.VALID,
        operation_authorized=True,
        updated_at=_UPDATED,
    )
    assert result == replace(before, alerts_enabled=True, updated_at=_UPDATED)
    assert result is not original
    assert result.criteria is criteria
    assert result.canonical_key == before.canonical_key
    assert not result.is_removed
    assert original == before
    assert another == other_before
    assert validate_stored_record(result) == result
    for attr in ("alerts_enabled", "updated_at"):
        with pytest.raises(FrozenInstanceError):
            setattr(result, attr, None)

    restored = SavedSearch.restore(
        saved_search_id=result.saved_search_id,
        owner_user_id=result.owner_user_id,
        criteria=result.criteria,
        name=result.name,
        alerts_enabled=result.alerts_enabled,
        created_at=result.created_at,
        updated_at=result.updated_at,
    )
    assert restored == result
    view = SavedSearchView.from_saved_search(
        result,
        validity=SavedSearchValidity.VALID,
        city_label="Synthetic city" if combined else None,
    )
    assert view.validity is SavedSearchValidity.VALID
    assert view.alerts_enabled is True
    assert view.criteria == criteria
    renamed = restored.rename(
        owner_user_id=_OWNER, name="New name", updated_at=_UPDATED
    )
    assert renamed.alerts_enabled is True
    assert renamed.criteria == result.criteria
    assert not renamed.opt_out_of_alerts(
        owner_user_id=_OWNER, updated_at=_UPDATED
    ).alerts_enabled
    removed = renamed.remove(owner_user_id=_OWNER, removed_at=_UPDATED)
    assert removed.is_removed
    assert removed.alerts_enabled is False


def test_opt_in_preserves_quota_and_duplicate_membership() -> None:
    records = [
        SavedSearch.create(
            saved_search_id=SavedSearchId(UUID(int=100 + index)),
            owner_user_id=_OWNER,
            criteria=_criteria(200 + index),
            created_at=_CREATED,
        )
        for index in range(10)
    ]
    first = records[0]
    records[0] = first.opt_in_to_alerts(
        owner_user_id=_OWNER,
        validity=SavedSearchValidity.VALID,
        operation_authorized=True,
        updated_at=_UPDATED,
    )
    assert records[0].alerts_enabled is True
    assert first.alerts_enabled is False
    assert all(not record.alerts_enabled for record in records[1:])
    duplicate = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=999)),
        owner_user_id=_OWNER,
        criteria=first.criteria,
        created_at=_CREATED,
    )
    with pytest.raises(DuplicateSavedSearchError):
        check_owner_creation_invariants(_OWNER, records, duplicate)
    extra = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=998)),
        owner_user_id=_OWNER,
        criteria=SavedSearchCriteria(),
        created_at=_CREATED,
    )
    with pytest.raises(SavedSearchQuotaExceededError):
        check_owner_creation_invariants(_OWNER, records, extra)
