"""Pure saved-search criteria replacement validation tests."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.application import saved_search_validation
from marketplace.discovery.application.saved_search_criteria_edit import (
    validate_criteria_replacement,
)
from marketplace.discovery.application.saved_search_ports import (
    SavedSearchNotFoundError,
)
from marketplace.discovery.application.saved_search_validation import (
    validate_owner_records,
)
from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
    SearchCriteriaValidationError,
)
from marketplace.discovery.domain.location import CityId, GeoPoint
from marketplace.discovery.domain.radius_matching import RadiusFilter
from marketplace.discovery.domain.saved_search import (
    DuplicateSavedSearchError,
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchQuotaExceededError,
    SavedSearchRadiusNotAuthorizedError,
    SavedSearchValidationError,
    check_owner_creation_invariants,
)
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.money import Currency, RentalPeriodUnit

OWNER = UserId(UUID(int=1))
CREATED = datetime(2026, 12, 31, 12, tzinfo=UTC)
REPLACEMENT = SearchCriteria(
    keyword=KeywordFilter("  Weekend CAMERA camera  "),
    city_id=CityId(UUID(int=301)),
    price=PriceFilter(
        Currency.EUR, RentalPeriodUnit.DAY, Decimal("0.00"), Decimal("5.00")
    ),
)


def _record(number: int, keyword: str, *, owner: UserId = OWNER) -> SavedSearch:
    return SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=number)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter(keyword)),
        created_at=CREATED,
    )


def test_missing_target_in_valid_owner_collection() -> None:
    original = _record(11, "tent")
    records = (original,)
    before = replace(original)
    assert validate_owner_records(OWNER, records) == records
    with pytest.raises(
        SavedSearchNotFoundError, match="^Saved search not found$"
    ) as error:
        validate_criteria_replacement(
            owner_user_id=OWNER,
            saved_search_id=SavedSearchId(UUID(int=12)),
            existing_non_removed=records,
            criteria=REPLACEMENT,
        )
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert records == (before,)


def test_equal_identity_values_preserve_all_normalized_filters() -> None:
    original = _record(11, "tent")
    records = (original,)
    before = replace(original)
    owner = UserId(UUID(int=OWNER.value.int))
    target = SavedSearchId(UUID(int=original.saved_search_id.value.int))
    assert owner is not OWNER
    assert target is not original.saved_search_id
    result = validate_criteria_replacement(
        owner_user_id=owner,
        saved_search_id=target,
        existing_non_removed=records,
        criteria=REPLACEMENT,
    )
    assert result == SavedSearchCriteria(
        keyword=KeywordFilter("weekend camera"),
        city_id=CityId(UUID(int=301)),
        price=PriceFilter(
            Currency.EUR, RentalPeriodUnit.DAY, Decimal("0"), Decimal("5")
        ),
    )
    assert records == (before,)


@pytest.mark.parametrize(
    "bad_collection", ["removed", "duplicate-id", "duplicate-key", "oversized"]
)
def test_inconsistent_owner_collections_are_rejected(bad_collection: str) -> None:
    target = _record(11, "tent")
    variants = {
        "removed": (
            target,
            _record(12, "stove").remove(owner_user_id=OWNER, removed_at=CREATED),
        ),
        "duplicate-id": (target, _record(11, "stove")),
        "duplicate-key": (target, _record(12, "tent")),
        "oversized": (target, *(_record(i, f"equipment {i}") for i in range(20, 30))),
    }
    records = variants[bad_collection]
    before = tuple(replace(record) for record in records)
    with pytest.raises(SavedSearchValidationError):
        validate_owner_records(OWNER, records)
    with pytest.raises(SavedSearchValidationError):
        validate_criteria_replacement(
            owner_user_id=OWNER,
            saved_search_id=target.saved_search_id,
            existing_non_removed=records,
            criteria=REPLACEMENT,
        )
    assert records == before


@pytest.mark.parametrize("field", ["owner", "target"])
def test_exact_identity_wrapper_required(field: str) -> None:
    target = _record(11, "tent")
    with pytest.raises(SavedSearchValidationError):
        validate_criteria_replacement(
            owner_user_id=cast(UserId, OWNER.value) if field == "owner" else OWNER,
            saved_search_id=cast(SavedSearchId, target.saved_search_id.value)
            if field == "target"
            else target.saved_search_id,
            existing_non_removed=(target,),
            criteria=REPLACEMENT,
        )


@pytest.mark.parametrize("peer_first", [False, True])
@pytest.mark.parametrize("at_cap", [False, True])
def test_canonical_peer_duplicate_rejected(peer_first: bool, at_cap: bool) -> None:
    target = replace(_record(11, "tent"), name="Camping gear")
    peer = replace(_record(12, "calm camera"), name="Photography", alerts_enabled=True)
    records = (peer, target) if peer_first else (target, peer)
    if at_cap:
        records += tuple(_record(i, f"equipment {i}") for i in range(20, 28))
    before = tuple(replace(record) for record in records)
    assert validate_owner_records(OWNER, records) == records
    with pytest.raises(
        DuplicateSavedSearchError, match="^An equivalent saved search already exists$"
    ):
        validate_criteria_replacement(
            owner_user_id=UserId(UUID(int=OWNER.value.int)),
            saved_search_id=SavedSearchId(UUID(int=target.saved_search_id.value.int)),
            existing_non_removed=records,
            criteria=SearchCriteria(keyword=KeywordFilter(" CAMERA   Calm camera ")),
        )
    assert records == before


@pytest.mark.parametrize("at_cap", [False, True])
def test_self_equivalence_and_unique_replacement_are_allowed(at_cap: bool) -> None:
    target = _record(11, "camera calm")
    records = (_record(12, "tent"), target)
    if at_cap:
        records += tuple(_record(i, f"equipment {i}") for i in range(20, 28))
    before = tuple(replace(record) for record in records)
    for keyword in ("CALM camera", "new bicycle"):
        proposed = SearchCriteria(keyword=KeywordFilter(keyword))
        assert validate_criteria_replacement(
            owner_user_id=UserId(UUID(int=OWNER.value.int)),
            saved_search_id=SavedSearchId(UUID(int=target.saved_search_id.value.int)),
            existing_non_removed=records,
            criteria=proposed,
        ) == SavedSearchCriteria.from_search_criteria(proposed)
        assert records == before


def test_foreign_collection_member_rejected_before_content_validation(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    target = _record(11, "tent")
    unrelated = _record(12, "synthetic private marker", owner=UserId(UUID(int=2)))
    records = (unrelated, target)
    before = tuple(replace(record) for record in records)
    inspected: list[object] = []
    original_validator = saved_search_validation.validate_stored_record

    def observe(record: object) -> SavedSearch:
        inspected.append(record)
        return original_validator(record)

    monkeypatch.setattr(saved_search_validation, "validate_stored_record", observe)
    with pytest.raises(
        SavedSearchValidationError, match="^Record is not active for this owner$"
    ) as error:
        validate_criteria_replacement(
            owner_user_id=OWNER,
            saved_search_id=target.saved_search_id,
            existing_non_removed=records,
            criteria=REPLACEMENT,
        )
    assert inspected == []
    assert "synthetic private marker" not in str(error.value) + caplog.text
    assert str(unrelated.owner_user_id.value) not in str(error.value) + caplog.text
    assert records == before


@pytest.mark.parametrize(
    ("peer_criteria", "proposed"),
    [
        pytest.param(
            SearchCriteria(city_id=CityId(UUID(int=301))),
            SearchCriteria(city_id=CityId(UUID(int=302))),
            id="city",
        ),
        pytest.param(
            SearchCriteria(keyword=KeywordFilter("camera calm")),
            SearchCriteria(keyword=KeywordFilter("camera steady")),
            id="keyword",
        ),
        pytest.param(
            SearchCriteria(price=PriceFilter(Currency.EUR, RentalPeriodUnit.DAY)),
            SearchCriteria(price=PriceFilter(Currency.USD, RentalPeriodUnit.DAY)),
            id="currency",
        ),
        pytest.param(
            SearchCriteria(price=PriceFilter(Currency.EUR, RentalPeriodUnit.DAY)),
            SearchCriteria(price=PriceFilter(Currency.EUR, RentalPeriodUnit.HOUR)),
            id="period",
        ),
        pytest.param(
            SearchCriteria(price=PriceFilter(Currency.EUR, RentalPeriodUnit.DAY)),
            SearchCriteria(
                price=PriceFilter(
                    Currency.EUR, RentalPeriodUnit.DAY, min_amount=Decimal("0")
                )
            ),
            id="zero-min",
        ),
        pytest.param(
            SearchCriteria(price=PriceFilter(Currency.EUR, RentalPeriodUnit.DAY)),
            SearchCriteria(
                price=PriceFilter(
                    Currency.EUR, RentalPeriodUnit.DAY, max_amount=Decimal("0")
                )
            ),
            id="zero-max",
        ),
        pytest.param(
            SearchCriteria(),
            SearchCriteria(price=PriceFilter(Currency.EUR, RentalPeriodUnit.DAY)),
            id="unit-only",
        ),
        pytest.param(
            SearchCriteria(price=PriceFilter(Currency.EUR, RentalPeriodUnit.DAY)),
            SearchCriteria(),
            id="filterless",
        ),
    ],
)
def test_distinct_canonical_predicates_are_not_duplicate(
    peer_criteria: SearchCriteria, proposed: SearchCriteria
) -> None:
    target = _record(11, "tent")
    peer = replace(
        _record(12, "stove"),
        criteria=SavedSearchCriteria.from_search_criteria(peer_criteria),
    )
    records = (target, peer)
    before = tuple(replace(record) for record in records)
    assert validate_criteria_replacement(
        owner_user_id=OWNER,
        saved_search_id=target.saved_search_id,
        existing_non_removed=records,
        criteria=proposed,
    ) == SavedSearchCriteria.from_search_criteria(proposed)
    assert records == before


def test_opted_out_historical_city_record_still_participates() -> None:
    target = _record(11, "tent")
    historical_city = CityId(UUID(int=9001))
    peer = replace(
        _record(12, "stove"), criteria=SavedSearchCriteria(city_id=historical_city)
    )
    records = (target, peer)
    before = tuple(replace(record) for record in records)
    assert not peer.alerts_enabled
    with pytest.raises(
        DuplicateSavedSearchError, match="^An equivalent saved search already exists$"
    ):
        validate_criteria_replacement(
            owner_user_id=OWNER,
            saved_search_id=target.saved_search_id,
            existing_non_removed=records,
            criteria=SearchCriteria(city_id=historical_city),
        )
    assert records == before


def test_creation_quota_is_unchanged() -> None:
    records = tuple(_record(i, f"equipment {i}") for i in range(20, 30))
    target = records[0]
    proposed = SearchCriteria(keyword=KeywordFilter("new bicycle"))
    replacement = validate_criteria_replacement(
        owner_user_id=OWNER,
        saved_search_id=target.saved_search_id,
        existing_non_removed=records,
        criteria=proposed,
    )
    assert replacement == SavedSearchCriteria.from_search_criteria(proposed)
    with pytest.raises(
        SavedSearchQuotaExceededError,
        match="^Maximum number of active saved searches reached$",
    ):
        check_owner_creation_invariants(OWNER, records, _record(50, "new bicycle"))


def test_radius_input_rejection_remains_private(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    target = _record(11, "tent")
    before = replace(target)
    # Synthetic coordinates, not a collected or real user's location.
    coordinates = GeoPoint(Decimal("0.123456"), Decimal("0.654321"))
    proposed = SearchCriteria(radius=RadiusFilter(coordinates, 5))
    with pytest.raises(
        SavedSearchRadiusNotAuthorizedError,
        match="^Saving radius search coordinates is not authorized$",
    ) as error:
        validate_criteria_replacement(
            owner_user_id=OWNER,
            saved_search_id=target.saved_search_id,
            existing_non_removed=(target,),
            criteria=proposed,
        )
    captured = capsys.readouterr()
    for private_value in (
        "0.123456",
        "0.654321",
        str(OWNER.value),
        str(target.saved_search_id.value),
    ):
        assert (
            private_value
            not in str(error.value) + caplog.text + captured.out + captured.err
        )
    assert target == before
    assert proposed.radius == RadiusFilter(coordinates, 5)


def test_invalid_input_and_price_validation_are_preserved() -> None:
    target = _record(11, "tent")
    before = replace(target)
    with pytest.raises(
        SavedSearchValidationError,
        match="^Exact validated search criteria are required$",
    ):
        validate_criteria_replacement(
            owner_user_id=OWNER,
            saved_search_id=target.saved_search_id,
            existing_non_removed=(target,),
            criteria=cast(SearchCriteria, None),
        )
    with pytest.raises(
        SearchCriteriaValidationError,
        match="^Minimum price cannot exceed maximum price$",
    ):
        PriceFilter(Currency.EUR, RentalPeriodUnit.DAY, Decimal("5"), Decimal("1"))
    assert target == before
