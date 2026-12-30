"""Pure domain TDD for non-coordinate saved search criteria (SAV-02a1)."""

import inspect
from dataclasses import FrozenInstanceError, dataclass, fields
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.domain.criteria import (
    KeywordFilter,
    PriceFilter,
    SearchCriteria,
)
from marketplace.discovery.domain.location import CityId, GeoPoint, ListingLocation
from marketplace.discovery.domain.matching import SearchCandidate, matches_listing
from marketplace.discovery.domain.radius_matching import RadiusFilter
from marketplace.discovery.domain.saved_search import (
    MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER,
    MAX_SAVED_SEARCH_NAME_LENGTH,
    CanonicalSearchCriteriaKey,
    DuplicateSavedSearchError,
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchQuotaExceededError,
    SavedSearchRadiusNotAuthorizedError,
    SavedSearchValidationError,
    SavedSearchValidity,
    canonical_criteria_key,
    check_owner_creation_invariants,
    format_saved_search_summary,
    normalize_saved_search_name,
)
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import ListingId

OWNER_ID = UserId(UUID(int=1))
OTHER_OWNER_ID = UserId(UUID(int=2))
CITY_A = CityId(UUID(int=10))
CITY_B = CityId(UUID(int=11))
CREATED_AT = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
LATER_AT = CREATED_AT + timedelta(minutes=15)
PRIVATE_LAT = "59.937512"
PRIVATE_LON = "30.308611"
PRIVATE_POINT = GeoPoint(Decimal(PRIVATE_LAT), Decimal(PRIVATE_LON))


def _id(number: int) -> SavedSearchId:
    return SavedSearchId(UUID(int=100 + number))


def _make_saved(
    number: int,
    *,
    owner_user_id: UserId = OWNER_ID,
    criteria: SearchCriteria | SavedSearchCriteria | None = None,
    name: str | None = None,
    alerts_enabled: bool = False,
    removed_at: datetime | None = None,
) -> SavedSearch:
    selected = criteria if criteria is not None else SavedSearchCriteria()
    if not alerts_enabled and removed_at is None:
        return SavedSearch.create(
            saved_search_id=_id(number),
            owner_user_id=owner_user_id,
            criteria=selected,
            created_at=CREATED_AT,
            name=name,
        )
    return SavedSearch.restore(
        saved_search_id=_id(number),
        owner_user_id=owner_user_id,
        criteria=selected,
        name=name,
        alerts_enabled=alerts_enabled,
        created_at=CREATED_AT,
        updated_at=removed_at or LATER_AT,
        removed_at=removed_at,
    )


def _assert_no_private_coordinates(*texts: str) -> None:
    for text in texts:
        assert PRIVATE_LAT not in text
        assert PRIVATE_LON not in text


def test_constants_errors_and_structural_non_coordinate_shape() -> None:
    assert MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER == 10
    assert MAX_SAVED_SEARCH_NAME_LENGTH == 80
    assert issubclass(SavedSearchValidationError, ValueError)
    assert issubclass(SavedSearchRadiusNotAuthorizedError, SavedSearchValidationError)
    assert issubclass(SavedSearchQuotaExceededError, ValueError)
    assert issubclass(DuplicateSavedSearchError, ValueError)
    assert SavedSearchValidity.VALID.value == "VALID"
    assert (
        SavedSearchValidity.INVALIDATED_CITY_UNAVAILABLE.value
        == "INVALIDATED_CITY_UNAVAILABLE"
    )
    assert tuple(f.name for f in fields(SavedSearchCriteria)) == (
        "price",
        "keyword",
        "city_id",
    )
    assert tuple(f.name for f in fields(CanonicalSearchCriteriaKey)) == (
        "keyword_tokens",
        "city_id",
        "price",
    )
    assert "alerts_enabled" not in inspect.signature(SavedSearch.create).parameters


@pytest.mark.parametrize(
    "radius_criteria",
    [
        SearchCriteria(radius=RadiusFilter(PRIVATE_POINT, 5)),
        SearchCriteria(
            city_id=CITY_A,
            keyword=KeywordFilter("камера"),
            price=PriceFilter(
                Currency.RUB, RentalPeriodUnit.DAY, max_amount=Decimal(5)
            ),
            radius=RadiusFilter(PRIVATE_POINT, 10),
        ),
    ],
)
def test_coordinate_bearing_criteria_fail_closed_everywhere(
    radius_criteria: SearchCriteria,
) -> None:
    with pytest.raises(SavedSearchRadiusNotAuthorizedError) as from_exc:
        SavedSearchCriteria.from_search_criteria(radius_criteria)
    with pytest.raises(SavedSearchRadiusNotAuthorizedError) as create_exc:
        SavedSearch.create(
            saved_search_id=_id(1),
            owner_user_id=OWNER_ID,
            criteria=radius_criteria,
            created_at=CREATED_AT,
        )
    with pytest.raises(SavedSearchRadiusNotAuthorizedError) as restore_exc:
        SavedSearch.restore(
            saved_search_id=_id(2),
            owner_user_id=OWNER_ID,
            criteria=radius_criteria,
            name=None,
            alerts_enabled=False,
            created_at=CREATED_AT,
            updated_at=CREATED_AT,
        )
    with pytest.raises(SavedSearchRadiusNotAuthorizedError) as key_exc:
        canonical_criteria_key(radius_criteria)
    with pytest.raises(SavedSearchValidationError) as direct_exc:
        SavedSearch(
            saved_search_id=_id(3),
            owner_user_id=OWNER_ID,
            criteria=cast(SavedSearchCriteria, radius_criteria),
            name=None,
            alerts_enabled=False,
            created_at=CREATED_AT,
            updated_at=CREATED_AT,
        )
    with pytest.raises(SavedSearchValidationError) as summary_exc:
        format_saved_search_summary(cast(SavedSearchCriteria, radius_criteria))

    for caught in (
        from_exc.value,
        create_exc.value,
        restore_exc.value,
        key_exc.value,
        direct_exc.value,
        summary_exc.value,
    ):
        _assert_no_private_coordinates(str(caught), repr(caught))


def test_saved_search_criteria_conversion_and_validation() -> None:
    unfiltered = SavedSearchCriteria.from_search_criteria(SearchCriteria())
    assert unfiltered.is_unfiltered
    assert unfiltered.to_search_criteria() == SearchCriteria()
    assert unfiltered.to_search_criteria().radius is None

    combined_source = SearchCriteria(
        keyword=KeywordFilter("велосипед"),
        city_id=CITY_A,
        price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, Decimal("0")),
    )
    converted = SavedSearchCriteria.from_search_criteria(combined_source)
    assert not converted.is_unfiltered
    assert converted.to_search_criteria() == combined_source
    assert converted.to_search_criteria().radius is None

    for attr, replacement in (
        ("price", None),
        ("keyword", None),
        ("city_id", CITY_B),
    ):
        with pytest.raises(FrozenInstanceError):
            setattr(converted, attr, replacement)

    for bad in (None, "велосипед", 42, object()):
        with pytest.raises(SavedSearchValidationError):
            SavedSearchCriteria.from_search_criteria(cast(SearchCriteria, bad))
        with pytest.raises(SavedSearchValidationError):
            canonical_criteria_key(cast(SearchCriteria, bad))

    with pytest.raises(SavedSearchValidationError):
        SavedSearchCriteria(price=cast(PriceFilter, Decimal("10")))
    with pytest.raises(SavedSearchValidationError):
        SavedSearchCriteria(keyword=cast(KeywordFilter, "велосипед"))
    with pytest.raises(SavedSearchValidationError):
        SavedSearchCriteria(city_id=cast(CityId, CITY_A.value))


@pytest.mark.parametrize("bad_id", [None, "123", 123, True, object()])
def test_saved_search_id_requires_uuid(bad_id: object) -> None:
    with pytest.raises(SavedSearchValidationError):
        SavedSearchId(cast(UUID, bad_id))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("Я", "Я"),
        ("  Камера в Москве  ", "Камера в Москве"),
        ("\u00a0" + "а" * 80 + "\u2003", "а" * 80),
        ("Бюджет до 500 ₽/день", "Бюджет до 500 ₽/день"),
    ],
)
def test_normalize_saved_search_name_accepts_valid_inputs(
    raw: str | None, expected: str | None
) -> None:
    assert normalize_saved_search_name(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        123,
        True,
        b"camera",
        ["camera"],
        "",
        "   ",
        "\u00a0\u2003",
        "а" * 81,
        " " + "а" * 81 + " ",
        "a\nb",
        "a\rb",
        "a\tb",
        "a\x00b",
        "a\x1fb",
        "a\x7fb",
        "a\u2028b",
        "a\u2029b",
        "a\ud800b",
    ],
)
def test_normalize_saved_search_name_rejects_invalid_values(raw: object) -> None:
    with pytest.raises(SavedSearchValidationError):
        normalize_saved_search_name(cast(str | None, raw))


def test_create_and_restore_enforce_lifecycle_timestamps_and_privacy() -> None:
    zero_offset = datetime(2026, 12, 29, 12, 0, tzinfo=timezone(timedelta(0)))
    created = SavedSearch.create(
        saved_search_id=_id(1),
        owner_user_id=OWNER_ID,
        criteria=SearchCriteria(keyword=KeywordFilter("секрет-камера"), city_id=CITY_A),
        created_at=zero_offset,
        name="  Секретное имя  ",
    )
    assert created.name == "Секретное имя"
    assert created.alerts_enabled is False
    assert created.created_at == CREATED_AT and created.created_at.tzinfo is UTC
    assert created.updated_at == CREATED_AT
    assert created.removed_at is None
    assert not created.is_removed
    for serialized in (
        repr(created),
        repr(created.criteria),
        repr(created.canonical_key),
    ):
        assert "секрет-камера" not in serialized
        assert "Секретное имя" not in serialized

    opted_in = SavedSearch.restore(
        saved_search_id=_id(2),
        owner_user_id=OWNER_ID,
        criteria=SearchCriteria(city_id=CITY_A),
        name=None,
        alerts_enabled=True,
        created_at=CREATED_AT,
        updated_at=LATER_AT,
    )
    assert opted_in.alerts_enabled is True
    assert not opted_in.is_removed

    removed = SavedSearch.restore(
        saved_search_id=_id(3),
        owner_user_id=OWNER_ID,
        criteria=SavedSearchCriteria(city_id=CITY_A),
        name=None,
        alerts_enabled=False,
        created_at=CREATED_AT,
        updated_at=LATER_AT,
        removed_at=LATER_AT,
    )
    assert removed.is_removed


@pytest.mark.parametrize(
    "bad_ts",
    [
        datetime(2026, 12, 29, 12, 0),
        datetime(2026, 12, 29, 15, 0, tzinfo=timezone(timedelta(hours=3))),
        "2026-12-29T12:00:00Z",
        None,
    ],
)
def test_saved_search_rejects_non_utc_timestamps(bad_ts: object) -> None:
    with pytest.raises(SavedSearchValidationError):
        SavedSearch.create(
            saved_search_id=_id(1),
            owner_user_id=OWNER_ID,
            criteria=SearchCriteria(),
            created_at=cast(datetime, bad_ts),
        )
    with pytest.raises(SavedSearchValidationError):
        SavedSearch.restore(
            saved_search_id=_id(1),
            owner_user_id=OWNER_ID,
            criteria=SavedSearchCriteria(),
            name=None,
            alerts_enabled=False,
            created_at=CREATED_AT,
            updated_at=cast(datetime, bad_ts),
        )


def test_saved_search_rejects_inconsistent_fields_on_restore() -> None:
    earlier = CREATED_AT - timedelta(seconds=1)
    with pytest.raises(SavedSearchValidationError):
        SavedSearch.restore(
            saved_search_id=cast(SavedSearchId, _id(1).value),
            owner_user_id=OWNER_ID,
            criteria=SavedSearchCriteria(),
            name=None,
            alerts_enabled=False,
            created_at=CREATED_AT,
            updated_at=CREATED_AT,
        )
    with pytest.raises(SavedSearchValidationError):
        SavedSearch.restore(
            saved_search_id=_id(1),
            owner_user_id=cast(UserId, OWNER_ID.value),
            criteria=SavedSearchCriteria(),
            name=None,
            alerts_enabled=False,
            created_at=CREATED_AT,
            updated_at=CREATED_AT,
        )
    for bad_flag in (1, 0, "false", None):
        with pytest.raises(SavedSearchValidationError):
            SavedSearch.restore(
                saved_search_id=_id(1),
                owner_user_id=OWNER_ID,
                criteria=SavedSearchCriteria(),
                name=None,
                alerts_enabled=cast(bool, bad_flag),
                created_at=CREATED_AT,
                updated_at=CREATED_AT,
            )
    with pytest.raises(SavedSearchValidationError):
        SavedSearch.restore(
            saved_search_id=_id(1),
            owner_user_id=OWNER_ID,
            criteria=SavedSearchCriteria(),
            name=None,
            alerts_enabled=False,
            created_at=CREATED_AT,
            updated_at=earlier,
        )
    with pytest.raises(SavedSearchValidationError):
        SavedSearch.restore(
            saved_search_id=_id(1),
            owner_user_id=OWNER_ID,
            criteria=SavedSearchCriteria(),
            name=None,
            alerts_enabled=False,
            created_at=CREATED_AT,
            updated_at=CREATED_AT,
            removed_at=earlier,
        )
    with pytest.raises(SavedSearchValidationError):
        SavedSearch.restore(
            saved_search_id=_id(1),
            owner_user_id=OWNER_ID,
            criteria=SavedSearchCriteria(),
            name=None,
            alerts_enabled=True,
            created_at=CREATED_AT,
            updated_at=LATER_AT,
            removed_at=LATER_AT,
        )


def test_canonical_equivalence_sorts_keywords_and_preserves_exact_money() -> None:
    key = canonical_criteria_key
    first_kw = KeywordFilter("blue camera")
    second_kw = KeywordFilter("camera blue")
    assert first_kw != second_kw
    assert key(SearchCriteria(keyword=first_kw)) == key(
        SearchCriteria(keyword=second_kw)
    )
    assert key(SearchCriteria(keyword=first_kw)).keyword_tokens == ("blue", "camera")

    decomposed = SearchCriteria(keyword=KeywordFilter("Е\u0308ж\u00a0КАМЕРА еж"))
    reordered = SearchCriteria(keyword=KeywordFilter("камера ёж"))
    assert key(decomposed) == key(reordered)

    zero_int = PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, min_amount=Decimal(0))
    zero_dec = PriceFilter(
        Currency.RUB, RentalPeriodUnit.DAY, min_amount=Decimal("0.00")
    )
    omitted_min = PriceFilter(Currency.RUB, RentalPeriodUnit.DAY)
    zero_max = PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, max_amount=Decimal("0"))
    other_unit = PriceFilter(Currency.RUB, RentalPeriodUnit.HOUR, min_amount=Decimal(0))
    other_curr = PriceFilter(Currency.USD, RentalPeriodUnit.DAY, min_amount=Decimal(0))

    assert key(SearchCriteria(price=zero_int)) == key(SearchCriteria(price=zero_dec))
    assert key(SearchCriteria(price=zero_dec)) != key(SearchCriteria(price=omitted_min))
    assert key(SearchCriteria(price=zero_max)) != key(SearchCriteria(price=omitted_min))
    assert key(SearchCriteria(price=zero_dec)) != key(SearchCriteria(price=other_unit))
    assert key(SearchCriteria(price=zero_dec)) != key(SearchCriteria(price=other_curr))
    assert key(SearchCriteria(city_id=CITY_A)) != key(SearchCriteria(city_id=CITY_B))
    assert key(SearchCriteria()) == key(SavedSearchCriteria())

    a = _make_saved(1, name="Имя 1", alerts_enabled=False)
    b = _make_saved(2, name="Имя 2", alerts_enabled=True)
    assert a.canonical_key == b.canonical_key


def test_owner_creation_invariants_enforce_quota_duplicates_and_precedence() -> None:
    existing = tuple(
        _make_saved(
            index,
            criteria=SavedSearchCriteria(keyword=KeywordFilter(f"item {index}")),
            name="Повторяющееся имя",
            alerts_enabled=(index % 2 == 0),
        )
        for index in range(1, 10)
    )
    tenth = _make_saved(
        10,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("item 10")),
        name="Повторяющееся имя",
    )
    check_owner_creation_invariants(OWNER_ID, existing, tenth)

    full_ten = (*existing, tenth)
    eleventh = _make_saved(
        11, criteria=SavedSearchCriteria(keyword=KeywordFilter("item 11"))
    )
    with pytest.raises(SavedSearchQuotaExceededError):
        check_owner_creation_invariants(OWNER_ID, full_ten, eleventh)

    duplicate_at_cap = _make_saved(
        12,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("10 item")),
        name="Другое имя",
    )
    with pytest.raises(DuplicateSavedSearchError):
        check_owner_creation_invariants(OWNER_ID, full_ten, duplicate_at_cap)

    unfiltered = _make_saved(20, criteria=SavedSearchCriteria())
    with pytest.raises(DuplicateSavedSearchError):
        check_owner_creation_invariants(
            OWNER_ID,
            (unfiltered,),
            _make_saved(21, criteria=SavedSearchCriteria(), name="Все"),
        )


def test_owner_creation_invariants_reject_invalid_and_tampered_records() -> None:
    candidate = _make_saved(1, criteria=SavedSearchCriteria(city_id=CITY_A))
    foreign = _make_saved(
        2, owner_user_id=OTHER_OWNER_ID, criteria=SavedSearchCriteria(city_id=CITY_B)
    )
    removed = _make_saved(
        3, criteria=SavedSearchCriteria(city_id=CITY_B), removed_at=LATER_AT
    )
    removed_candidate = _make_saved(
        4, criteria=SavedSearchCriteria(city_id=CITY_A), removed_at=LATER_AT
    )

    with pytest.raises(SavedSearchValidationError):
        check_owner_creation_invariants(cast(UserId, OWNER_ID.value), (), candidate)
    with pytest.raises(SavedSearchValidationError):
        check_owner_creation_invariants(OWNER_ID, (), foreign)
    with pytest.raises(SavedSearchValidationError):
        check_owner_creation_invariants(OWNER_ID, (), removed_candidate)
    with pytest.raises(SavedSearchValidationError):
        check_owner_creation_invariants(OWNER_ID, (foreign,), candidate)
    with pytest.raises(SavedSearchValidationError):
        check_owner_creation_invariants(OWNER_ID, (removed,), candidate)
    with pytest.raises(SavedSearchValidationError):
        check_owner_creation_invariants(
            OWNER_ID, (cast(SavedSearch, object()),), candidate
        )

    tampered = _make_saved(5, criteria=SavedSearchCriteria(city_id=CITY_B))
    object.__setattr__(
        tampered,
        "criteria",
        SearchCriteria(city_id=CITY_B, radius=RadiusFilter(PRIVATE_POINT, 5)),
    )
    with pytest.raises(SavedSearchValidationError) as exc:
        check_owner_creation_invariants(OWNER_ID, (tampered,), candidate)
    _assert_no_private_coordinates(str(exc.value), repr(exc.value))

    tampered_candidate = _make_saved(6, criteria=SavedSearchCriteria(city_id=CITY_B))
    object.__setattr__(
        tampered_candidate,
        "criteria",
        SearchCriteria(radius=RadiusFilter(PRIVATE_POINT, 5)),
    )
    with pytest.raises(SavedSearchValidationError) as cand_exc:
        check_owner_creation_invariants(OWNER_ID, (), tampered_candidate)
    _assert_no_private_coordinates(str(cand_exc.value), repr(cand_exc.value))


@pytest.mark.parametrize(
    ("criteria", "city_label", "city_unavailable", "expected"),
    [
        (SavedSearchCriteria(), None, False, "Все объявления"),
        (
            SavedSearchCriteria(keyword=KeywordFilter("Е\u0308ж  камера")),
            None,
            False,
            "«еж камера»",
        ),
        (SavedSearchCriteria(city_id=CITY_A), "Минск", False, "Минск"),
        (
            SavedSearchCriteria(city_id=CITY_A),
            "Железногорск, Курская область",
            False,
            "Железногорск, Курская область",
        ),
        (
            SavedSearchCriteria(city_id=CITY_A),
            "Минск",
            True,
            "Минск (недоступен)",
        ),
        (SavedSearchCriteria(city_id=CITY_A), None, True, "Недоступный город"),
        (SavedSearchCriteria(city_id=CITY_A), None, False, "Недоступный город"),
        (
            SavedSearchCriteria(price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY)),
            None,
            False,
            "₽/день",
        ),
        (
            SavedSearchCriteria(price=PriceFilter(Currency.USD, RentalPeriodUnit.HOUR)),
            None,
            False,
            "USD/час",
        ),
        (
            SavedSearchCriteria(price=PriceFilter(Currency.EUR, RentalPeriodUnit.WEEK)),
            None,
            False,
            "EUR/неделю",
        ),
        (
            SavedSearchCriteria(
                price=PriceFilter(Currency.RUB, RentalPeriodUnit.MONTH)
            ),
            None,
            False,
            "₽/месяц",
        ),
        (
            SavedSearchCriteria(
                price=PriceFilter(
                    Currency.RUB, RentalPeriodUnit.DAY, min_amount=Decimal("0")
                )
            ),
            None,
            False,
            "от 0.00 ₽/день",
        ),
        (
            SavedSearchCriteria(
                price=PriceFilter(
                    Currency.EUR, RentalPeriodUnit.MONTH, max_amount=Decimal("1500.5")
                )
            ),
            None,
            False,
            "до 1500.50 EUR/месяц",
        ),
        (
            SavedSearchCriteria(
                price=PriceFilter(
                    Currency.USD,
                    RentalPeriodUnit.HOUR,
                    min_amount=Decimal("0"),
                    max_amount=Decimal("25.5"),
                )
            ),
            None,
            False,
            "0.00–25.50 USD/час",
        ),
        (
            SavedSearchCriteria(
                keyword=KeywordFilter("камера"),
                city_id=CITY_A,
                price=PriceFilter(
                    Currency.RUB, RentalPeriodUnit.DAY, min_amount=Decimal("500")
                ),
            ),
            "Москва",
            False,
            "«камера» · Москва · от 500.00 ₽/день",
        ),
    ],
)
def test_privacy_safe_russian_summary_formatting(
    criteria: SavedSearchCriteria,
    city_label: str | None,
    city_unavailable: bool,
    expected: str,
) -> None:
    summary = format_saved_search_summary(
        criteria, city_label=city_label, city_unavailable=city_unavailable
    )
    assert summary == expected
    assert str(CITY_A.value) not in summary


@pytest.mark.parametrize(
    ("criteria", "city_label", "city_unavailable"),
    [
        (cast(SavedSearchCriteria, None), None, False),
        (cast(SavedSearchCriteria, SearchCriteria()), None, False),
        (SavedSearchCriteria(), "Москва", False),
        (SavedSearchCriteria(city_id=CITY_A), "", False),
        (SavedSearchCriteria(city_id=CITY_A), "   ", False),
        (SavedSearchCriteria(city_id=CITY_A), "Москва\n1", False),
        (SavedSearchCriteria(city_id=CITY_A), cast(str, 123), False),
        (SavedSearchCriteria(city_id=CITY_A), "Москва", cast(bool, 1)),
    ],
)
def test_russian_summary_rejects_invalid_inputs(
    criteria: SavedSearchCriteria,
    city_label: str | None,
    city_unavailable: bool,
) -> None:
    with pytest.raises(SavedSearchValidationError):
        format_saved_search_summary(
            criteria, city_label=city_label, city_unavailable=city_unavailable
        )


def test_saved_non_coordinate_criteria_preserve_shared_matching_parity() -> None:
    public_state = ListingAvailabilityState(
        ListingId(UUID(int=50)),
        ListingStatus.APPROVED,
        content_version=2,
        approved_content_version=2,
        is_active=True,
    )
    candidates = (
        SearchCandidate(
            public_state,
            "Зелёный велосипед 100%",
            "Бесплатный прокат с замком_1",
            RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
            ListingLocation(CITY_A),
        ),
        SearchCandidate(
            public_state,
            "Зелёный велосипед 100%",
            "Прокат с замком_1",
            RentalPrice(Decimal("0.00"), Currency.USD, RentalPeriodUnit.DAY),
            ListingLocation(CITY_A),
        ),
        SearchCandidate(
            public_state,
            "Зелёный велосипед 100%",
            "Прокат с замком_1",
            RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.HOUR),
            ListingLocation(CITY_A),
        ),
        SearchCandidate(
            public_state,
            "Зелёный велосипед 100%",
            "Прокат с замком_1",
            RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
            ListingLocation(CITY_B),
        ),
        SearchCandidate(
            ListingAvailabilityState(
                ListingId(UUID(int=51)),
                ListingStatus.APPROVED,
                content_version=2,
                approved_content_version=2,
                is_active=True,
                is_restricted=True,
            ),
            "Зелёный велосипед 100%",
            "Прокат с замком_1",
            RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
            ListingLocation(CITY_A),
        ),
    )
    source = SearchCriteria(
        keyword=KeywordFilter("ЗАМКОМ_1 зелЕ\u0308ный 100%"),
        city_id=CITY_A,
        price=PriceFilter(
            Currency.RUB,
            RentalPeriodUnit.DAY,
            min_amount=Decimal("0"),
            max_amount=Decimal("0.00"),
        ),
    )
    saved = SavedSearch.create(
        saved_search_id=_id(99),
        owner_user_id=OWNER_ID,
        criteria=source,
        created_at=CREATED_AT,
    )
    restored_criteria = saved.criteria.to_search_criteria()
    decisions = [matches_listing(restored_criteria, item) for item in candidates]
    expected = [matches_listing(source, item) for item in candidates]
    assert decisions == expected == [True, False, False, False, False]


@dataclass(frozen=True)
class _RadiusSavedCriteria(SavedSearchCriteria):
    radius: RadiusFilter | None = None


@dataclass(frozen=True)
class _BypassRadiusSavedCriteria(SavedSearchCriteria):
    radius: RadiusFilter | None = None

    def __post_init__(self) -> None:
        pass


@dataclass(frozen=True)
class _ExtraSavedCriteria(SavedSearchCriteria):
    extra: str = "extra"


@dataclass(frozen=True)
class _BypassExtraSavedCriteria(SavedSearchCriteria):
    extra: str = "extra"

    def __post_init__(self) -> None:
        pass


@dataclass(frozen=True)
class _ExtraSearchCriteria(SearchCriteria):
    extra: str = "extra"


@dataclass(frozen=True)
class _PriceFilterSub(PriceFilter):
    tag: str = "sub"


@dataclass(frozen=True, init=False)
class _KeywordFilterSub(KeywordFilter):
    pass


@dataclass(frozen=True)
class _CityIdSub(CityId):
    tag: str = "sub"


@dataclass(frozen=True)
class _SavedSearchIdSub(SavedSearchId):
    pass


class _UuidSub(UUID):
    pass


@dataclass(frozen=True)
class _UserIdSub(UserId):
    pass


@dataclass(frozen=True)
class _SavedSearchSub(SavedSearch):
    extra: str = "extra"


@dataclass(frozen=True)
class _BypassSavedSearchSub(SavedSearch):
    extra: str = "extra"

    def __post_init__(self) -> None:
        pass


def _assert_rejected_across_boundaries(
    criteria: SavedSearchCriteria,
    *,
    expected_error: type[SavedSearchValidationError],
) -> None:
    candidate = _make_saved(1, criteria=SavedSearchCriteria(city_id=CITY_B))
    tampered = _make_saved(2, criteria=SavedSearchCriteria(city_id=CITY_A))
    object.__setattr__(tampered, "criteria", criteria)

    with pytest.raises(expected_error) as unfiltered_exc:
        _ = criteria.is_unfiltered
    with pytest.raises(expected_error) as to_search_exc:
        criteria.to_search_criteria()
    with pytest.raises(expected_error) as create_exc:
        SavedSearch.create(
            saved_search_id=_id(10),
            owner_user_id=OWNER_ID,
            criteria=criteria,
            created_at=CREATED_AT,
        )
    with pytest.raises(expected_error) as restore_exc:
        SavedSearch.restore(
            saved_search_id=_id(11),
            owner_user_id=OWNER_ID,
            criteria=criteria,
            name=None,
            alerts_enabled=False,
            created_at=CREATED_AT,
            updated_at=CREATED_AT,
        )
    with pytest.raises(expected_error) as direct_exc:
        SavedSearch(
            saved_search_id=_id(12),
            owner_user_id=OWNER_ID,
            criteria=criteria,
            name=None,
            alerts_enabled=False,
            created_at=CREATED_AT,
            updated_at=CREATED_AT,
        )
    with pytest.raises(expected_error) as key_exc:
        canonical_criteria_key(criteria)
    with pytest.raises(expected_error) as collection_exc:
        check_owner_creation_invariants(OWNER_ID, (tampered,), candidate)
    with pytest.raises(expected_error) as summary_exc:
        format_saved_search_summary(criteria)

    for caught in (
        unfiltered_exc.value,
        to_search_exc.value,
        create_exc.value,
        restore_exc.value,
        direct_exc.value,
        key_exc.value,
        collection_exc.value,
        summary_exc.value,
    ):
        _assert_no_private_coordinates(str(caught), repr(caught))


def test_saved_search_criteria_subclasses_fail_closed_across_all_boundaries() -> None:
    radius = RadiusFilter(PRIVATE_POINT, 5)
    with pytest.raises(SavedSearchRadiusNotAuthorizedError) as ctor_radius_exc:
        _RadiusSavedCriteria(city_id=CITY_A, radius=radius)
    _assert_no_private_coordinates(
        str(ctor_radius_exc.value), repr(ctor_radius_exc.value)
    )
    with pytest.raises(SavedSearchValidationError):
        _ExtraSavedCriteria(city_id=CITY_A)
    with pytest.raises(SavedSearchValidationError):
        _BypassRadiusSavedCriteria.from_search_criteria(SearchCriteria())

    bypass_radius = _BypassRadiusSavedCriteria(city_id=CITY_A, radius=radius)
    _assert_rejected_across_boundaries(
        bypass_radius, expected_error=SavedSearchRadiusNotAuthorizedError
    )
    bypass_extra = _BypassExtraSavedCriteria(city_id=CITY_A)
    _assert_rejected_across_boundaries(
        bypass_extra, expected_error=SavedSearchValidationError
    )


def test_search_criteria_and_filter_subclasses_are_rejected_everywhere() -> None:
    price_sub = _PriceFilterSub(Currency.RUB, RentalPeriodUnit.DAY, Decimal("0.00"))
    keyword_sub = _KeywordFilterSub("велосипед")
    city_sub = _CityIdSub(CITY_A.value)
    assert price_sub != PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, Decimal("0.00"))

    with pytest.raises(SavedSearchRadiusNotAuthorizedError) as sub_radius_exc:
        SavedSearchCriteria.from_search_criteria(
            _ExtraSearchCriteria(radius=RadiusFilter(PRIVATE_POINT, 5))
        )
    _assert_no_private_coordinates(
        str(sub_radius_exc.value), repr(sub_radius_exc.value)
    )

    for bad_search in (
        _ExtraSearchCriteria(city_id=CITY_A),
        SearchCriteria(price=price_sub),
        SearchCriteria(keyword=keyword_sub),
        SearchCriteria(city_id=city_sub),
    ):
        with pytest.raises(SavedSearchValidationError):
            SavedSearchCriteria.from_search_criteria(bad_search)
        with pytest.raises(SavedSearchValidationError):
            SavedSearch.create(
                saved_search_id=_id(20),
                owner_user_id=OWNER_ID,
                criteria=bad_search,
                created_at=CREATED_AT,
            )
        with pytest.raises(SavedSearchValidationError):
            SavedSearch.restore(
                saved_search_id=_id(21),
                owner_user_id=OWNER_ID,
                criteria=bad_search,
                name=None,
                alerts_enabled=False,
                created_at=CREATED_AT,
                updated_at=CREATED_AT,
            )
        with pytest.raises(SavedSearchValidationError):
            canonical_criteria_key(bad_search)

    with pytest.raises(SavedSearchValidationError):
        SavedSearchCriteria(price=price_sub)
    with pytest.raises(SavedSearchValidationError):
        SavedSearchCriteria(keyword=keyword_sub)
    with pytest.raises(SavedSearchValidationError):
        SavedSearchCriteria(city_id=city_sub)

    for field_name, sub_value in (
        ("price", price_sub),
        ("keyword", keyword_sub),
        ("city_id", city_sub),
    ):
        tampered_criteria = SavedSearchCriteria()
        object.__setattr__(tampered_criteria, field_name, sub_value)
        _assert_rejected_across_boundaries(
            tampered_criteria, expected_error=SavedSearchValidationError
        )


def test_aggregate_and_identity_subclasses_are_rejected() -> None:
    with pytest.raises(SavedSearchValidationError):
        _SavedSearchIdSub(UUID(int=1))
    with pytest.raises(SavedSearchValidationError):
        SavedSearchId(_UuidSub(int=1))
    with pytest.raises(SavedSearchValidationError):
        SavedSearch.create(
            saved_search_id=_id(30),
            owner_user_id=_UserIdSub(OWNER_ID.value),
            criteria=SavedSearchCriteria(),
            created_at=CREATED_AT,
        )
    with pytest.raises(SavedSearchValidationError):
        _SavedSearchSub(
            saved_search_id=_id(31),
            owner_user_id=OWNER_ID,
            criteria=SavedSearchCriteria(),
            name=None,
            alerts_enabled=False,
            created_at=CREATED_AT,
            updated_at=CREATED_AT,
        )
    with pytest.raises(SavedSearchValidationError):
        _BypassSavedSearchSub.create(
            saved_search_id=_id(32),
            owner_user_id=OWNER_ID,
            criteria=SavedSearchCriteria(),
            created_at=CREATED_AT,
        )
    with pytest.raises(SavedSearchValidationError):
        _BypassSavedSearchSub.restore(
            saved_search_id=_id(33),
            owner_user_id=OWNER_ID,
            criteria=SavedSearchCriteria(),
            name=None,
            alerts_enabled=False,
            created_at=CREATED_AT,
            updated_at=CREATED_AT,
        )
    bypass_saved = _BypassSavedSearchSub(
        saved_search_id=_id(34),
        owner_user_id=OWNER_ID,
        criteria=SavedSearchCriteria(city_id=CITY_A),
        name=None,
        alerts_enabled=False,
        created_at=CREATED_AT,
        updated_at=CREATED_AT,
    )
    candidate = _make_saved(35, criteria=SavedSearchCriteria(city_id=CITY_B))
    with pytest.raises(SavedSearchValidationError):
        check_owner_creation_invariants(_UserIdSub(OWNER_ID.value), (), candidate)
    with pytest.raises(SavedSearchValidationError):
        check_owner_creation_invariants(OWNER_ID, (bypass_saved,), candidate)
    with pytest.raises(SavedSearchValidationError):
        check_owner_creation_invariants(OWNER_ID, (), bypass_saved)
