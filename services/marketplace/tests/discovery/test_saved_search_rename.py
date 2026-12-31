"""Domain behavior of editable owner-supplied saved-search names."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.application.saved_search_ports import SavedSearchView
from marketplace.discovery.domain.criteria import KeywordFilter, PriceFilter
from marketplace.discovery.domain.location import CityId
from marketplace.discovery.domain.saved_search import (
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


def test_rename_replaces_owned_name() -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    edited = created + timedelta(minutes=5)
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=created,
        name="Camera gear",
    )

    renamed = original.rename(
        owner_user_id=owner, name="  Weekend rentals  ", updated_at=edited
    )

    assert renamed.name == "Weekend rentals"
    assert renamed.updated_at == edited
    assert original.name == "Camera gear"
    assert original.updated_at == created


@pytest.mark.parametrize(
    ("previous", "requested", "expected", "minutes"),
    [
        ("Camera gear", None, None, 5),
        (None, None, None, 5),
        (None, "  Camera gear  ", "Camera gear", 5),
        ("Camera gear", "  Camera gear ", "Camera gear", 5),
        ("Camera gear", "Camera gear", "Camera gear", 0),
    ],
)
def test_rename_explicit_name_edits(
    previous: str | None,
    requested: str | None,
    expected: str | None,
    minutes: int,
) -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    edited = created + timedelta(minutes=minutes)
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=created,
        name=previous,
    )
    before = replace(original)

    renamed = original.rename(owner_user_id=owner, name=requested, updated_at=edited)

    assert renamed == replace(before, name=expected, updated_at=edited)
    assert renamed is not original
    assert original == before
    owner_view = SavedSearchView.from_saved_search(
        renamed, validity=SavedSearchValidity.VALID
    )
    assert owner_view.name == expected
    assert owner_view.display_title == (expected or "Все объявления")


def test_rename_rejects_missing_owner_value() -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=created,
        name="Camera gear",
    )
    before = replace(original)

    with pytest.raises(SavedSearchValidationError):
        original.rename(
            owner_user_id=cast(UserId, None),
            name="Camera gear",
            updated_at=created,
        )

    assert original == before


def test_rename_checks_matching_owner_value() -> None:
    owner = UserId(UUID(int=1))
    equivalent = UserId(UUID(int=1))
    different = UserId(UUID(int=3))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=created,
        name="Camera gear",
    )
    before = replace(original)

    assert (
        original.rename(
            owner_user_id=equivalent, name=original.name, updated_at=created
        )
        == before
    )
    with pytest.raises(SavedSearchValidationError):
        original.rename(owner_user_id=different, name=original.name, updated_at=created)

    assert original == before


@pytest.mark.parametrize("requested", ["Weekend rentals", None])
def test_rename_rejects_removed_record(requested: str | None) -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    removed_at = created + timedelta(minutes=5)
    removed = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=created,
        name="Camera gear",
    ).remove(owner_user_id=owner, removed_at=removed_at)
    before = replace(removed)

    with pytest.raises(SavedSearchValidationError):
        removed.rename(owner_user_id=owner, name=requested, updated_at=removed_at)

    assert removed == before
    assert removed.removed_at == removed_at


class DerivedTimestamp(datetime):
    """Ordinary datetime subtype with no customized behavior."""


@pytest.mark.parametrize(
    "edit_time",
    [
        pytest.param(datetime(2026, 12, 31, 12, 1, tzinfo=UTC), id="regression"),
        pytest.param(datetime(2026, 12, 31, 12, 11), id="naive"),
        pytest.param(
            datetime(2026, 12, 31, 12, 11, tzinfo=timezone(timedelta(hours=1))),
            id="nonzero-offset",
        ),
        pytest.param(None, id="missing-value"),
        pytest.param(
            DerivedTimestamp(2026, 12, 31, 12, 11, tzinfo=UTC),
            id="datetime-subclass",
        ),
    ],
)
def test_rename_rejects_invalid_edit_time(edit_time: datetime | None) -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        name="Camera gear",
        alerts_enabled=False,
        created_at=created,
        updated_at=created + timedelta(minutes=10),
    )
    before = replace(original)

    with pytest.raises(SavedSearchValidationError):
        original.rename(
            owner_user_id=owner,
            name="Weekend rentals",
            updated_at=cast(datetime, edit_time),
        )

    assert original == before


def test_rename_canonicalizes_valid_edit_time() -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=created,
    )
    edited = datetime(
        2026,
        12,
        31,
        12,
        11,
        5,
        654321,
        tzinfo=timezone(timedelta(0), "zero"),
    )

    renamed = original.rename(
        owner_user_id=owner, name="Camera gear", updated_at=edited
    )

    assert renamed.updated_at == edited
    assert renamed.updated_at.tzinfo is UTC
    assert type(renamed.updated_at) is datetime
    assert renamed.updated_at.microsecond == 654321


class DerivedName(str):
    """Ordinary string subtype with no customized behavior."""


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(" ", id="blank"),
        pytest.param("é" * 81, id="overlength"),
        pytest.param("a\nb", id="control"),
        pytest.param("a\u2028b", id="line-separator"),
        pytest.param("a\u2029b", id="paragraph-separator"),
        pytest.param("a" + chr(0xD800), id="surrogate"),
        pytest.param(12, id="non-string"),
        pytest.param(DerivedName("Camera gear"), id="string-subclass"),
    ],
)
def test_rename_rejects_invalid_name(name: object) -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=created,
        name="Camera gear",
    )
    before = replace(original)

    with pytest.raises(SavedSearchValidationError):
        original.rename(
            owner_user_id=owner,
            name=cast(str, name),
            updated_at=created,
        )

    assert original == before


@pytest.mark.parametrize("normalized", ["é", "é" * 80], ids=["min", "max"])
def test_rename_accepts_trimmed_length_boundary(normalized: str) -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    original = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=created,
    )

    renamed = original.rename(
        owner_user_id=owner, name=f"  {normalized}  ", updated_at=created
    )

    assert renamed.name == normalized
    assert type(renamed.name) is str


@pytest.mark.parametrize("alerts_enabled", [False, True])
def test_rename_preserves_combined_criteria_and_subscription(
    alerts_enabled: bool,
) -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    edited = created + timedelta(minutes=5)
    criteria = SavedSearchCriteria(
        keyword=KeywordFilter("camera tripod"),
        city_id=CityId(UUID(int=3)),
        price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, max_amount=Decimal("0")),
    )
    original = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=criteria,
        name="Camera gear",
        alerts_enabled=alerts_enabled,
        created_at=created,
        updated_at=created,
    )
    before = replace(original)

    renamed = original.rename(
        owner_user_id=owner, name="Weekend gear", updated_at=edited
    )

    assert renamed == replace(before, name="Weekend gear", updated_at=edited)
    assert renamed.saved_search_id == before.saved_search_id
    assert renamed.owner_user_id == before.owner_user_id
    assert renamed.criteria is criteria
    assert renamed.canonical_key == before.canonical_key
    assert renamed.alerts_enabled is alerts_enabled
    assert renamed.created_at == created
    assert renamed.removed_at is None
    assert original == before
    for attr in ("name", "updated_at"):
        with pytest.raises(FrozenInstanceError):
            setattr(renamed, attr, None)

    restored = SavedSearch.restore(
        saved_search_id=renamed.saved_search_id,
        owner_user_id=renamed.owner_user_id,
        criteria=renamed.criteria,
        name=renamed.name,
        alerts_enabled=renamed.alerts_enabled,
        created_at=renamed.created_at,
        updated_at=renamed.updated_at,
    )
    assert restored == renamed
    removed = restored.remove(
        owner_user_id=owner, removed_at=edited + timedelta(minutes=5)
    )
    assert removed.is_removed
    assert removed.name == renamed.name
    assert removed.criteria == renamed.criteria
    assert removed.alerts_enabled is False


def test_rename_allows_duplicate_names_at_creation_quota() -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    records: list[SavedSearch] = []
    for index in range(10):
        candidate = SavedSearch.create(
            saved_search_id=SavedSearchId(UUID(int=100 + index)),
            owner_user_id=owner,
            criteria=SavedSearchCriteria(city_id=CityId(UUID(int=200 + index))),
            created_at=created,
            name=f"Search {index}",
        )
        check_owner_creation_invariants(owner, records, candidate)
        records.append(candidate)
    extra = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=111)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(),
        created_at=created,
    )
    with pytest.raises(SavedSearchQuotaExceededError):
        check_owner_creation_invariants(owner, records, extra)

    renamed = records[-1].rename(
        owner_user_id=owner, name=records[0].name, updated_at=created
    )

    assert len(records) == 10
    assert renamed.name == records[0].name
    assert renamed.canonical_key == records[-1].canonical_key
    assert renamed.canonical_key != records[0].canonical_key
    assert renamed.saved_search_id == records[-1].saved_search_id
    assert records[-1].name == "Search 9"


class DerivedOwner(UserId):
    """Ordinary owner-value subtype without customized behavior."""


@pytest.mark.parametrize("case", ["missing", "subclass", "name", "time", "removed"])
def test_rename_rejections_are_sanitized_and_immutable(case: str) -> None:
    owner = UserId(UUID(int=1))
    created = datetime(2026, 12, 31, 12, tzinfo=UTC)
    active = SavedSearch.restore(
        saved_search_id=SavedSearchId(UUID(int=2)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("synthetic-keyword")),
        name="Synthetic label",
        alerts_enabled=True,
        created_at=created,
        updated_at=created,
    )
    if case == "removed":
        active = active.remove(owner_user_id=owner, removed_at=created)
    before = replace(active)
    supplied_owner = owner
    supplied_name: str | None = active.name
    supplied_time = created
    if case == "missing":
        supplied_owner = cast(UserId, None)
    elif case == "subclass":
        supplied_owner = DerivedOwner(owner.value)
    elif case == "name":
        supplied_name = "synthetic-raw-input\n"
    elif case == "time":
        supplied_time = created - timedelta(seconds=1)

    with pytest.raises(SavedSearchValidationError) as error:
        active.rename(
            owner_user_id=supplied_owner,
            name=supplied_name,
            updated_at=supplied_time,
        )

    for marker in (
        "Synthetic label",
        "synthetic-keyword",
        "synthetic-raw-input",
        str(owner.value),
        str(active.saved_search_id.value),
    ):
        assert marker not in str(error.value)
    assert active == before
