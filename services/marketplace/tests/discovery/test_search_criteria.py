from decimal import ROUND_UP, Decimal, localcontext
from typing import cast
from uuid import UUID

import pytest

from marketplace.discovery.domain.criteria import (
    PriceFilter,
    SearchCriteria,
    SearchCriteriaValidationError,
    matches_eligible_price_criteria,
)
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.money import (
    MAX_REPRESENTABLE_AMOUNT,
    Currency,
    MoneyValidationError,
    RentalPeriodUnit,
    RentalPrice,
)
from marketplace.listings.domain.values import ListingId

LISTING_ID = ListingId(UUID(int=101))
ELIGIBLE_STATE = ListingAvailabilityState(
    listing_id=LISTING_ID,
    status=ListingStatus.APPROVED,
    content_version=2,
    approved_content_version=2,
    is_active=True,
    is_restricted=False,
)


@pytest.mark.parametrize(
    ("minimum", "maximum", "expected_min", "expected_max"),
    [
        (None, None, None, None),
        ("0", None, "0.00", None),
        ("-0.00", None, "0.00", None),
        (None, "0", None, "0.00"),
        ("0", "-0", "0.00", "0.00"),
        ("100.5", None, "100.50", None),
        (None, "500", None, "500.00"),
        ("250.5", "250.50", "250.50", "250.50"),
        ("10", "9999999999999999.99", "10.00", "9999999999999999.99"),
        (
            "9999999999999999.99",
            "9999999999999999.99",
            "9999999999999999.99",
            "9999999999999999.99",
        ),
    ],
)
def test_price_filter_normalizes_optional_and_equal_bounds(
    minimum: str | None,
    maximum: str | None,
    expected_min: str | None,
    expected_max: str | None,
) -> None:
    with localcontext(prec=1, rounding=ROUND_UP):
        price_filter = PriceFilter(
            currency=Currency.RUB,
            period_unit=RentalPeriodUnit.DAY,
            min_amount=None if minimum is None else Decimal(minimum),
            max_amount=None if maximum is None else Decimal(maximum),
        )

    assert price_filter.currency is Currency.RUB
    assert price_filter.period_unit is RentalPeriodUnit.DAY
    assert (
        None if price_filter.min_amount is None else str(price_filter.min_amount)
    ) == expected_min
    assert (
        None if price_filter.max_amount is None else str(price_filter.max_amount)
    ) == expected_max


@pytest.mark.parametrize(
    ("minimum", "maximum"),
    [
        (Decimal("0.01"), Decimal("0")),
        (Decimal("10.01"), Decimal("10.00")),
        (MAX_REPRESENTABLE_AMOUNT, Decimal("9999999999999999.98")),
    ],
)
def test_price_filter_rejects_reversed_ranges(
    minimum: Decimal, maximum: Decimal
) -> None:
    with pytest.raises(SearchCriteriaValidationError, match="Minimum price"):
        PriceFilter(
            currency=Currency.RUB,
            period_unit=RentalPeriodUnit.DAY,
            min_amount=minimum,
            max_amount=maximum,
        )


@pytest.mark.parametrize(
    "amount",
    [
        Decimal("-0.01"),
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        Decimal("1.005"),
        Decimal("0.001"),
        Decimal("1.000"),
        Decimal("0.000"),
        Decimal("10000000000000000"),
        0.0,
        0,
        1,
        True,
        False,
        "10",
    ],
)
def test_price_filter_rejects_invalid_bounds_and_preserves_cause(
    amount: object,
) -> None:
    invalid = cast(Decimal, amount)
    with pytest.raises(SearchCriteriaValidationError) as min_error:
        PriceFilter(
            currency=Currency.RUB,
            period_unit=RentalPeriodUnit.DAY,
            min_amount=invalid,
        )
    assert isinstance(min_error.value.__cause__, MoneyValidationError)

    with pytest.raises(SearchCriteriaValidationError) as max_error:
        PriceFilter(
            currency=Currency.RUB,
            period_unit=RentalPeriodUnit.DAY,
            max_amount=invalid,
        )
    assert isinstance(max_error.value.__cause__, MoneyValidationError)


@pytest.mark.parametrize(
    ("currency", "period_unit"),
    [
        ("RUB", RentalPeriodUnit.DAY),
        (None, RentalPeriodUnit.DAY),
        (Currency.RUB, "DAY"),
        (Currency.RUB, None),
    ],
)
def test_price_filter_requires_supported_currency_and_period_enums(
    currency: object, period_unit: object
) -> None:
    with pytest.raises(SearchCriteriaValidationError) as error:
        PriceFilter(
            currency=cast(Currency, currency),
            period_unit=cast(RentalPeriodUnit, period_unit),
        )
    assert isinstance(error.value.__cause__, MoneyValidationError)


def test_from_optional_returns_none_when_all_price_fields_are_omitted() -> None:
    assert PriceFilter.from_optional() is None


def test_from_optional_accepts_unit_only_and_bounded_filters() -> None:
    unit_only = PriceFilter.from_optional(
        currency=Currency.EUR, period_unit=RentalPeriodUnit.WEEK
    )
    assert unit_only == PriceFilter(Currency.EUR, RentalPeriodUnit.WEEK)

    zero_min = PriceFilter.from_optional(
        currency=Currency.EUR,
        period_unit=RentalPeriodUnit.WEEK,
        min_amount=Decimal("-0"),
    )
    assert zero_min == PriceFilter(
        Currency.EUR, RentalPeriodUnit.WEEK, Decimal("0.00"), None
    )
    assert zero_min != unit_only

    bounded = PriceFilter.from_optional(
        currency=Currency.USD,
        period_unit=RentalPeriodUnit.HOUR,
        min_amount=Decimal("0"),
        max_amount=Decimal("25.5"),
    )
    assert bounded == PriceFilter(
        Currency.USD, RentalPeriodUnit.HOUR, Decimal("0.00"), Decimal("25.50")
    )

    with pytest.raises(SearchCriteriaValidationError):
        PriceFilter.from_optional(
            currency=Currency.RUB,
            period_unit=RentalPeriodUnit.DAY,
            min_amount=Decimal("20"),
            max_amount=Decimal("10"),
        )


@pytest.mark.parametrize(
    ("currency", "period_unit", "min_amount", "max_amount"),
    [
        (Currency.RUB, None, None, None),
        (None, RentalPeriodUnit.DAY, None, None),
        (None, None, Decimal("0"), None),
        (None, None, None, Decimal("0")),
        (None, None, Decimal("10"), Decimal("20")),
        (Currency.RUB, None, Decimal("10"), None),
        (None, RentalPeriodUnit.DAY, None, Decimal("10")),
        ("RUB", RentalPeriodUnit.DAY, None, None),
        (Currency.RUB, "DAY", None, None),
    ],
)
def test_from_optional_rejects_partial_unit_or_bounds_without_unit(
    currency: object,
    period_unit: object,
    min_amount: Decimal | None,
    max_amount: Decimal | None,
) -> None:
    with pytest.raises(SearchCriteriaValidationError):
        PriceFilter.from_optional(
            currency=cast(Currency | None, currency),
            period_unit=cast(RentalPeriodUnit | None, period_unit),
            min_amount=min_amount,
            max_amount=max_amount,
        )


@pytest.mark.parametrize(
    ("amount", "minimum", "maximum", "expected"),
    [
        ("0.00", None, None, True),
        ("0.00", "0", None, True),
        ("0.00", None, "0", True),
        ("0.00", "0", "0.00", True),
        ("0.00", "0.01", None, False),
        ("0.01", None, "0", False),
        ("0.01", "0.01", None, True),
        ("250.50", "250.5", "250.50", True),
        ("250.49", "250.5", "250.50", False),
        ("250.51", "250.5", "250.50", False),
        ("100.00", "100.00", "200.00", True),
        ("200.00", "100.00", "200.00", True),
        ("99.99", "100.00", "200.00", False),
        ("200.01", "100.00", "200.00", False),
        ("9999999999999999.99", None, None, True),
        ("9999999999999999.99", "9999999999999999.99", None, True),
        ("9999999999999999.98", "9999999999999999.99", None, False),
    ],
)
def test_price_filter_matches_inclusive_bounds_and_free_rentals(
    amount: str, minimum: str | None, maximum: str | None, expected: bool
) -> None:
    price_filter = PriceFilter(
        currency=Currency.RUB,
        period_unit=RentalPeriodUnit.DAY,
        min_amount=None if minimum is None else Decimal(minimum),
        max_amount=None if maximum is None else Decimal(maximum),
    )
    price = RentalPrice(Decimal(amount), Currency.RUB, RentalPeriodUnit.DAY)

    assert price_filter.matches(price) is expected


@pytest.mark.parametrize(
    ("currency", "period_unit"),
    [(Currency.USD, RentalPeriodUnit.DAY), (Currency.RUB, RentalPeriodUnit.HOUR)],
)
@pytest.mark.parametrize("amount", ["0.00", "100.00"])
def test_price_filter_never_matches_incompatible_currency_or_period(
    currency: Currency, period_unit: RentalPeriodUnit, amount: str
) -> None:
    listing_price = RentalPrice(Decimal(amount), currency, period_unit)
    unit_only = PriceFilter(Currency.RUB, RentalPeriodUnit.DAY)
    zero_exact = PriceFilter(
        Currency.RUB, RentalPeriodUnit.DAY, Decimal("0"), Decimal("0")
    )
    wide = PriceFilter(
        Currency.RUB, RentalPeriodUnit.DAY, Decimal("0"), MAX_REPRESENTABLE_AMOUNT
    )

    assert not unit_only.matches(listing_price)
    assert not zero_exact.matches(listing_price)
    assert not wide.matches(listing_price)


def test_search_criteria_supports_unfiltered_mixed_unit_browsing_and_validates_types() -> (
    None
):
    unfiltered = SearchCriteria()
    assert unfiltered.price is None
    assert unfiltered.is_unfiltered
    assert unfiltered.matches_price(
        RentalPrice(Decimal("0"), Currency.RUB, RentalPeriodUnit.HOUR)
    )
    assert unfiltered.matches_price(
        RentalPrice(MAX_REPRESENTABLE_AMOUNT, Currency.EUR, RentalPeriodUnit.MONTH)
    )

    price_filter = PriceFilter(Currency.RUB, RentalPeriodUnit.DAY)
    filtered = SearchCriteria(price=price_filter)
    assert not filtered.is_unfiltered
    assert filtered.matches_price(
        RentalPrice(Decimal("0"), Currency.RUB, RentalPeriodUnit.DAY)
    )
    assert not filtered.matches_price(
        RentalPrice(Decimal("0"), Currency.USD, RentalPeriodUnit.DAY)
    )

    with pytest.raises(SearchCriteriaValidationError):
        SearchCriteria(
            price=cast(
                PriceFilter,
                RentalPrice(Decimal("10"), Currency.RUB, RentalPeriodUnit.DAY),
            )
        )
    for invalid_price in (None, Decimal("0"), "0", 0):
        with pytest.raises(SearchCriteriaValidationError):
            unfiltered.matches_price(cast(RentalPrice, invalid_price))
        with pytest.raises(SearchCriteriaValidationError):
            price_filter.matches(cast(RentalPrice, invalid_price))


def test_matches_eligible_price_criteria_for_eligible_listings() -> None:
    free_rub_day = RentalPrice(Decimal("0"), Currency.RUB, RentalPeriodUnit.DAY)
    paid_rub_day = RentalPrice(Decimal("250.50"), Currency.RUB, RentalPeriodUnit.DAY)
    free_usd_day = RentalPrice(Decimal("0"), Currency.USD, RentalPeriodUnit.DAY)

    unfiltered = SearchCriteria()
    exact_paid = SearchCriteria(
        price=PriceFilter(
            Currency.RUB, RentalPeriodUnit.DAY, Decimal("250.5"), Decimal("250.50")
        )
    )
    free_only = SearchCriteria(
        price=PriceFilter(
            Currency.RUB, RentalPeriodUnit.DAY, Decimal("0"), Decimal("0")
        )
    )

    assert matches_eligible_price_criteria(
        unfiltered, availability=ELIGIBLE_STATE, price=free_rub_day
    )
    assert matches_eligible_price_criteria(
        unfiltered, availability=ELIGIBLE_STATE, price=free_usd_day
    )
    assert matches_eligible_price_criteria(
        exact_paid, availability=ELIGIBLE_STATE, price=paid_rub_day
    )
    assert matches_eligible_price_criteria(
        free_only, availability=ELIGIBLE_STATE, price=free_rub_day
    )
    assert not matches_eligible_price_criteria(
        exact_paid, availability=ELIGIBLE_STATE, price=free_rub_day
    )
    assert not matches_eligible_price_criteria(
        exact_paid,
        availability=ELIGIBLE_STATE,
        price=RentalPrice(Decimal("250.51"), Currency.RUB, RentalPeriodUnit.DAY),
    )
    assert not matches_eligible_price_criteria(
        free_only, availability=ELIGIBLE_STATE, price=free_usd_day
    )
    assert not matches_eligible_price_criteria(
        unfiltered, availability=ELIGIBLE_STATE, price=None
    )
    assert not matches_eligible_price_criteria(
        free_only, availability=ELIGIBLE_STATE, price=None
    )


@pytest.mark.parametrize(
    "availability",
    [
        None,
        ListingAvailabilityState(
            listing_id=LISTING_ID, status=ListingStatus.DRAFT, content_version=1
        ),
        ListingAvailabilityState(
            listing_id=LISTING_ID,
            status=ListingStatus.PENDING_MODERATION,
            content_version=1,
        ),
        ListingAvailabilityState(
            listing_id=LISTING_ID, status=ListingStatus.REJECTED, content_version=1
        ),
        ListingAvailabilityState(
            listing_id=LISTING_ID,
            status=ListingStatus.APPROVED,
            content_version=1,
            approved_content_version=1,
            is_active=False,
        ),
        ListingAvailabilityState(
            listing_id=LISTING_ID,
            status=ListingStatus.APPROVED,
            content_version=2,
            approved_content_version=1,
            is_active=True,
        ),
        ListingAvailabilityState(
            listing_id=LISTING_ID,
            status=ListingStatus.APPROVED,
            content_version=1,
            approved_content_version=1,
            is_active=True,
            is_restricted=True,
        ),
    ],
)
def test_matches_eligible_price_criteria_denies_every_ineligible_state(
    availability: ListingAvailabilityState | None,
) -> None:
    price = RentalPrice(Decimal("0"), Currency.RUB, RentalPeriodUnit.DAY)
    criteria = SearchCriteria(
        price=PriceFilter(Currency.RUB, RentalPeriodUnit.DAY, Decimal("0"))
    )

    assert not matches_eligible_price_criteria(
        SearchCriteria(), availability=availability, price=price
    )
    assert not matches_eligible_price_criteria(
        criteria, availability=availability, price=price
    )
    assert not matches_eligible_price_criteria(
        criteria, availability=availability, price=None
    )


def test_matches_eligible_price_criteria_rejects_invalid_argument_types() -> None:
    valid_price = RentalPrice(Decimal("10"), Currency.RUB, RentalPeriodUnit.DAY)
    criteria = SearchCriteria()

    with pytest.raises(SearchCriteriaValidationError):
        matches_eligible_price_criteria(
            cast(SearchCriteria, None), availability=None, price=valid_price
        )
    with pytest.raises(SearchCriteriaValidationError):
        matches_eligible_price_criteria(
            criteria,
            availability=cast(ListingAvailabilityState, "APPROVED"),
            price=valid_price,
        )
    with pytest.raises(SearchCriteriaValidationError):
        matches_eligible_price_criteria(
            criteria, availability=None, price=cast(RentalPrice, Decimal("10"))
        )
