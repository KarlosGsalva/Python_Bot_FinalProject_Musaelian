"""Owner-controlled matching-alert opt-out on an existing saved search."""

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


def test_opt_out_disables_owned_search() -> None:
    owner = UserId(UUID(int=1))
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        name=None,
        alerts_enabled=True,
        created_at=now,
        updated_at=now,
    )

    result = original.opt_out_of_alerts(
        owner_user_id=UserId(UUID(int=1)), updated_at=now
    )

    assert result.alerts_enabled is False
    assert original.alerts_enabled is True


@pytest.mark.parametrize(
    "requested_owner",
    [
        pytest.param(UserId(UUID(int=3)), id="different-owner"),
        pytest.param(None, id="missing-owner"),
        pytest.param("not-an-owner-id", id="invalid-owner-type"),
    ],
)
def test_opt_out_rejects_foreign_or_malformed_owner(
    requested_owner: object,
) -> None:
    owner = UserId(UUID(int=1))
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        name=None,
        alerts_enabled=True,
        created_at=now,
        updated_at=now,
    )

    with pytest.raises(SavedSearchValidationError):
        original.opt_out_of_alerts(
            owner_user_id=cast(UserId, requested_owner), updated_at=now
        )

    assert original.alerts_enabled is True


def test_opt_out_rejects_removed_search() -> None:
    owner = UserId(UUID(int=1))
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=now,
    ).remove(owner_user_id=owner, removed_at=now)

    with pytest.raises(SavedSearchValidationError):
        original.opt_out_of_alerts(owner_user_id=owner, updated_at=now)

    assert original.is_removed
    assert original.alerts_enabled is False


def test_opt_out_records_transition_time() -> None:
    owner = UserId(UUID(int=1))
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    requested = now + timedelta(minutes=5, microseconds=123)
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        name=None,
        alerts_enabled=True,
        created_at=now,
        updated_at=now,
    )

    result = original.opt_out_of_alerts(owner_user_id=owner, updated_at=requested)

    assert result.updated_at == requested
    assert result.alerts_enabled is False
    assert original.updated_at == now


class DerivedTimestamp(datetime):
    """Ordinary datetime subtype without modified methods."""


@pytest.mark.parametrize(
    "requested",
    [
        pytest.param(datetime(2026, 12, 31, 12, 1, tzinfo=UTC), id="regression"),
        pytest.param(datetime(2026, 12, 31, 12, 6), id="naive"),
        pytest.param(
            datetime(2026, 12, 31, 12, 6, tzinfo=timezone(timedelta(hours=1))),
            id="nonzero-offset",
        ),
        pytest.param(None, id="missing-value"),
        pytest.param(
            DerivedTimestamp(2026, 12, 31, 12, 6, tzinfo=UTC),
            id="datetime-subclass",
        ),
    ],
)
def test_opt_out_rejects_invalid_transition_time(requested: object) -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    previous = created + timedelta(minutes=5)
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        name=None,
        alerts_enabled=True,
        created_at=created,
        updated_at=previous,
    )

    with pytest.raises(SavedSearchValidationError):
        original.opt_out_of_alerts(
            owner_user_id=owner, updated_at=cast(datetime, requested)
        )

    assert original.updated_at == previous
    assert original.alerts_enabled is True


def test_opt_out_canonicalizes_valid_zero_offset_time() -> None:
    owner = UserId(UUID(int=1))
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    requested = datetime(
        2026, 12, 31, 12, 6, 5, 654321, tzinfo=timezone(timedelta(0), "zero")
    )
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        name=None,
        alerts_enabled=True,
        created_at=now,
        updated_at=now,
    )

    result = original.opt_out_of_alerts(owner_user_id=owner, updated_at=requested)

    assert result.updated_at == requested
    assert result.updated_at.tzinfo is UTC
    assert type(result.updated_at) is datetime
    assert result.updated_at.microsecond == 654321


def test_repeated_opt_out_preserves_state() -> None:
    owner = UserId(UUID(int=1))
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        name=None,
        alerts_enabled=False,
        created_at=now,
        updated_at=now,
    )

    result = original.opt_out_of_alerts(
        owner_user_id=owner, updated_at=now + timedelta(minutes=5)
    )

    assert result.updated_at == now
    assert result == original
    assert result.alerts_enabled is False


@pytest.mark.parametrize("name", [None, "Camera gear"])
@pytest.mark.parametrize("combined", [False, True])
def test_opt_out_preserves_record_and_read_contract(
    name: str | None, combined: bool
) -> None:
    owner = UserId(UUID(int=1))
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    criteria = (
        SavedSearchCriteria(
            keyword=KeywordFilter("camera tripod"),
            city_id=CityId(UUID(int=12)),
            price=PriceFilter(
                Currency.RUB, RentalPeriodUnit.DAY, max_amount=Decimal("0")
            ),
        )
        if combined
        else SavedSearchCriteria()
    )
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=criteria,
        name=name,
        alerts_enabled=True,
        created_at=now,
        updated_at=now,
    )
    another = replace(original, saved_search_id=SavedSearchId(UUID(int=3)))
    before = replace(original)
    later = now + timedelta(minutes=5)
    result = original.opt_out_of_alerts(owner_user_id=owner, updated_at=later)

    assert result == replace(before, alerts_enabled=False, updated_at=later)
    assert result is not original
    assert result.criteria is criteria
    assert result.canonical_key == original.canonical_key
    assert not result.is_removed
    assert original == before
    assert another.alerts_enabled is True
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
    renamed = restored.rename(owner_user_id=owner, name="New name", updated_at=later)
    assert renamed.alerts_enabled is False
    assert renamed.criteria == result.criteria

    if combined:
        view = SavedSearchView.from_saved_search(
            result, validity=SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE
        )
        assert view.validity is SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE
        assert view.alerts_enabled is False
        assert view.criteria == criteria
        assert view.criteria.city_id == CityId(UUID(int=12))
    else:
        view = SavedSearchView.from_saved_search(
            result, validity=SavedSearchValidity.VALID
        )
        assert view.alerts_enabled is False
        assert view.criteria.is_unfiltered


def test_opt_out_preserves_quota_and_duplicate_membership() -> None:
    owner = UserId(UUID(int=1))
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    records = [
        SavedSearch.restore(
            saved_search_id=SavedSearchId(UUID(int=100 + index)),
            owner_user_id=owner,
            criteria=SavedSearchCriteria(city_id=CityId(UUID(int=200 + index))),
            name=None,
            alerts_enabled=True,
            created_at=now,
            updated_at=now,
        )
        for index in range(10)
    ]
    first = records[0]
    records[0] = first.opt_out_of_alerts(owner_user_id=owner, updated_at=now)
    assert all(record.alerts_enabled for record in records[1:])
    duplicate = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=999)),
        owner_user_id=owner,
        criteria=first.criteria,
        created_at=now,
    )
    with pytest.raises(DuplicateSavedSearchError):
        check_owner_creation_invariants(owner, records, duplicate)
    extra = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=998)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=now,
    )
    with pytest.raises(SavedSearchQuotaExceededError):
        check_owner_creation_invariants(owner, records, extra)


class DerivedOwner(UserId):
    """Ordinary owner subtype without overridden methods."""


class DerivedUUID(UUID):
    """Ordinary UUID subtype without overridden methods."""


class UnexpectedEquality:
    """An invalid identity whose equality operation must not be used."""

    def __eq__(self, other: object) -> bool:
        raise AssertionError("Unexpected identity comparison")


@pytest.mark.parametrize("alerts_enabled", [False, True])
@pytest.mark.parametrize(
    "case", ["foreign", "subtype", "uuid-subtype", "stored", "equality", "time"]
)
def test_opt_out_validation_and_no_private_details(
    alerts_enabled: bool, case: str
) -> None:
    owner = UserId(UUID(int=1))
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    later = now + timedelta(minutes=5)
    stored = UserId(DerivedUUID(int=1)) if case == "stored" else owner
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=stored,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("private-keyword")),
        name="private-name",
        alerts_enabled=alerts_enabled,
        created_at=now,
        updated_at=later,
    )
    requested = {
        "foreign": UserId(UUID(int=3)),
        "subtype": DerivedOwner(UUID(int=1)),
        "uuid-subtype": UserId(DerivedUUID(int=1)),
        "stored": owner,
        "equality": cast(UserId, UnexpectedEquality()),
        "time": owner,
    }[case]
    before = replace(original)
    with pytest.raises(SavedSearchValidationError) as error:
        original.opt_out_of_alerts(
            owner_user_id=requested, updated_at=now if case == "time" else later
        )
    for private in (
        "private-keyword",
        "private-name",
        str(owner.value),
        str(original.saved_search_id.value),
    ):
        assert private not in str(error.value)
    assert original == before


class InvalidTimezone(tzinfo):
    """Synthetic timezone returning invalid or inconsistent offsets."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.calls = 0

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        self.calls += 1
        if self.mode == "raises":
            raise ValueError("private-timezone-marker")
        if self.mode == "wrong-type":
            return cast(timedelta, "private-timezone-marker")
        if self.mode == "inconsistent" and self.calls > 1:
            return timedelta(hours=1)
        return timedelta(0)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "synthetic"


@pytest.mark.parametrize("mode", ["raises", "inconsistent", "wrong-type"])
def test_opt_out_rejects_malformed_timezone(mode: str) -> None:
    owner = UserId(UUID(int=1))
    now = datetime(2026, 12, 31, 12, tzinfo=UTC)
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=now,
    )
    with pytest.raises(SavedSearchValidationError) as error:
        original.opt_out_of_alerts(
            owner_user_id=owner, updated_at=now.replace(tzinfo=InvalidTimezone(mode))
        )
    assert "private-timezone-marker" not in str(error.value)
    assert original.updated_at == now
