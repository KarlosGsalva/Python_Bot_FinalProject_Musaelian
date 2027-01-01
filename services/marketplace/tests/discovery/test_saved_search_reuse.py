"""Saved-search interactive reuse eligibility, independent of alert subscription."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
)
from marketplace.discovery.domain.location import CityId
from marketplace.discovery.domain.saved_search import (
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchValidationError,
    SavedSearchValidity,
    _owner_uuid_int,
    _reuse_eligible,
)
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.money import Currency, RentalPeriodUnit


class _UserIdSubclass(UserId):
    pass


class _UUIDSubclass(UUID):
    pass


def _detached_owner(case: str) -> object:
    """Build validator inputs only; no aggregate or protected operation is involved."""
    match case:
        case "exact":
            return UserId(UUID(int=7))
        case "absent":
            return None
        case "wrong-type":
            return 7
        case "owner-subclass":
            return _UserIdSubclass(UUID(int=7))
        case "uuid-subclass":
            return UserId(_UUIDSubclass(int=7))
        case "missing-value":
            return object.__new__(UserId)

    raw = object.__new__(UUID)
    if case != "missing-int":
        object.__setattr__(
            raw,
            "int",
            {"boolean-int": True, "negative-int": -1, "overflow-int": 1 << 128}[case],
        )
    return UserId(raw)


@pytest.mark.parametrize(
    "case",
    [
        "exact",
        "absent",
        "wrong-type",
        "owner-subclass",
        "uuid-subclass",
        "missing-value",
        "missing-int",
        "boolean-int",
        "negative-int",
        "overflow-int",
    ],
)
def test_owner_scalar_validation(case: str) -> None:
    candidate = cast(UserId, _detached_owner(case))
    if case == "exact":
        assert _owner_uuid_int(candidate) == 7
    else:
        with pytest.raises(SavedSearchValidationError):
            _owner_uuid_int(candidate)


_VALID = SavedSearchValidity.VALID


@pytest.mark.parametrize(
    ("a", "b", "removed", "validity", "authorized", "expected"),
    [
        pytest.param(7, 7, False, _VALID, True, True, id="eligible"),
        pytest.param(7, 9, False, _VALID, True, False, id="unequal-scalars"),
        pytest.param(7, 7, True, _VALID, True, False, id="removed"),
        pytest.param(
            7,
            7,
            False,
            SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE,
            True,
            False,
            id="invalidated",
        ),
        pytest.param(7, 7, False, None, True, False, id="missing-validity"),
        pytest.param(7, 7, False, "VALID", True, False, id="string-validity"),
        pytest.param(7, 7, False, True, True, False, id="boolean-validity"),
        pytest.param(7, 7, False, _VALID, False, False, id="denied"),
        pytest.param(7, 7, False, _VALID, None, False, id="missing-authorization"),
        pytest.param(7, 7, False, _VALID, 1, False, id="integer-authorization"),
        pytest.param(7, 7, False, _VALID, "yes", False, id="string-authorization"),
    ],
)
def test_reuse_eligibility(
    a: int, b: int, removed: bool, validity: object, authorized: object, expected: bool
) -> None:
    assert (
        _reuse_eligible(
            stored_owner=a,
            acting_owner=b,
            removed=removed,
            validity=validity,
            operation_authorized=authorized,
        )
        is expected
    )


_OWNER = UserId(UUID(int=7))
_CREATED = datetime(2026, 12, 31, 12, tzinfo=UTC)
_LATER = _CREATED + timedelta(minutes=1)
_CITY = CityId(UUID(int=11))
_KEYWORD = KeywordFilter("Камера  Штатив камера")


def _make_record(
    criteria: SavedSearchCriteria | None = None,
    *,
    subscription: str = "default-off",
    removed: bool = False,
) -> SavedSearch:
    record = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=13)),
        owner_user_id=_OWNER,
        criteria=criteria if criteria is not None else SavedSearchCriteria(),
        created_at=_CREATED,
        name="Synthetic test search",
    )
    if subscription != "default-off":
        record = record.opt_in_to_alerts(
            owner_user_id=_OWNER,
            validity=_VALID,
            operation_authorized=True,
            updated_at=_LATER,
        )
        if subscription == "opted-out":
            record = record.opt_out_of_alerts(
                owner_user_id=_OWNER,
                updated_at=_LATER + timedelta(minutes=1),
            )
    if removed:
        record = record.remove(owner_user_id=_OWNER, removed_at=_LATER)
    return record


def _attempt_reuse(
    record: SavedSearch, *, owner: UserId = _OWNER
) -> SearchCriteria | SavedSearchValidationError:
    """Capture an actual denial or authorized result for behavioral assertions."""
    try:
        return record.criteria_for_reuse(
            owner_user_id=owner, validity=_VALID, operation_authorized=True
        )
    except SavedSearchValidationError as exc:
        return exc


@pytest.mark.parametrize(
    ("removed", "validity", "authorized"),
    [
        pytest.param(True, _VALID, True, id="removed"),
        pytest.param(
            False,
            SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE,
            True,
            id="invalidated",
        ),
        pytest.param(False, None, True, id="missing-validity"),
        pytest.param(False, "VALID", True, id="string-validity"),
        pytest.param(False, True, True, id="boolean-validity"),
        pytest.param(False, _VALID, False, id="denied"),
        pytest.param(False, _VALID, None, id="missing-authorization"),
        pytest.param(False, _VALID, 1, id="integer-authorization"),
        pytest.param(False, _VALID, "yes", id="string-authorization"),
    ],
)
def test_reuse_denied(
    removed: bool,
    validity: object,
    authorized: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _make_record(
        SavedSearchCriteria(keyword=_KEYWORD, city_id=_CITY), removed=removed
    )
    before = replace(record)
    calls = 0

    def unexpected_conversion(_criteria: SavedSearchCriteria) -> SearchCriteria:
        nonlocal calls
        calls += 1
        raise AssertionError("Denied reuse reached criteria conversion")

    monkeypatch.setattr(
        SavedSearchCriteria, "to_search_criteria", unexpected_conversion
    )
    with pytest.raises(SavedSearchValidationError) as denial:
        record.criteria_for_reuse(
            owner_user_id=_OWNER,
            validity=cast(SavedSearchValidity, validity),
            operation_authorized=cast(bool, authorized),
        )
    assert type(denial.value) is SavedSearchValidationError
    assert str(denial.value) == "Saved search reuse is not authorized"
    assert calls == 0
    assert record == before


def _price(minimum: str | None = None, maximum: str | None = None) -> PriceFilter:
    return PriceFilter(
        Currency.USD,
        RentalPeriodUnit.DAY,
        min_amount=Decimal(minimum) if minimum is not None else None,
        max_amount=Decimal(maximum) if maximum is not None else None,
    )


@pytest.mark.parametrize(
    "expected",
    [
        pytest.param(SearchCriteria(), id="filterless"),
        pytest.param(
            SearchCriteria(keyword=_KEYWORD, city_id=_CITY, price=_price("0", "45.67")),
            id="combined",
        ),
        pytest.param(SearchCriteria(price=_price()), id="unit-only"),
        pytest.param(SearchCriteria(price=_price("0")), id="zero-min"),
        pytest.param(SearchCriteria(price=_price(maximum="0")), id="zero-max"),
        pytest.param(SearchCriteria(price=_price("2.50")), id="positive-min"),
        pytest.param(SearchCriteria(price=_price(maximum="73.21")), id="positive-max"),
        pytest.param(SearchCriteria(price=_price("1.23", "45.67")), id="bounded"),
    ],
)
def test_reuse_returns_current_criteria(expected: SearchCriteria) -> None:
    record = _make_record(SavedSearchCriteria.from_search_criteria(expected))
    before = replace(record)
    result = _attempt_reuse(record)
    assert record == before
    assert isinstance(result, SearchCriteria), (
        f"Authorized reuse did not return criteria: {result}"
    )
    assert result == expected
    assert result.radius is None
    if expected.keyword is not None:
        assert result.keyword is not None
        assert result.keyword.tokens == ("камера", "штатив")


@pytest.mark.parametrize("subscription", ["default-off", "opted-out", "opted-in"])
def test_reuse_preserves_subscription_and_state(subscription: str) -> None:
    expected = SearchCriteria(keyword=_KEYWORD)
    record = _make_record(
        SavedSearchCriteria.from_search_criteria(expected), subscription=subscription
    )
    before = replace(record)
    assert record.alerts_enabled is (subscription == "opted-in")
    result = _attempt_reuse(record)
    assert record == before
    assert record.alerts_enabled is (subscription == "opted-in")
    assert isinstance(result, SearchCriteria), (
        f"Authorized reuse did not return criteria: {result}"
    )
    assert result == expected


def test_reuse_accepts_equivalent_owner_value() -> None:
    record = _make_record()
    owner = UserId(UUID(int=7))
    assert owner == _OWNER
    assert owner is not _OWNER
    before = replace(record)
    result = _attempt_reuse(record, owner=owner)
    assert record == before
    assert isinstance(result, SearchCriteria), (
        f"Authorized reuse did not return criteria: {result}"
    )
    assert result == SearchCriteria()


def test_reuse_is_repeatable() -> None:
    expected = SearchCriteria(city_id=_CITY)
    record = _make_record(SavedSearchCriteria.from_search_criteria(expected))
    before = replace(record)
    first = _attempt_reuse(record)
    assert record == before
    assert isinstance(first, SearchCriteria), (
        f"Authorized reuse did not return criteria: {first}"
    )
    assert first == expected
    second = _attempt_reuse(record)
    assert second == first
    assert record == before
