from decimal import ROUND_UP, Decimal, localcontext
from typing import cast

import pytest

from marketplace.listings.domain.money import (
    MAX_REPRESENTABLE_AMOUNT,
    Currency,
    IncompatiblePriceComparisonError,
    MoneyValidationError,
    RentalPeriodUnit,
    RentalPrice,
)


@pytest.mark.parametrize("amount", ["0", "0.00", "-0", "-0.00"])
def test_zero_prices_are_canonical_and_free(amount: str) -> None:
    price = RentalPrice(Decimal(amount), Currency.RUB, RentalPeriodUnit.HOUR)

    assert str(price.amount) == "0.00"
    assert price.is_free


@pytest.mark.parametrize(
    ("amount", "normalized"),
    [
        ("100", "100.00"),
        ("100.5", "100.50"),
        ("100.50", "100.50"),
        ("1E+15", "1000000000000000.00"),
        ("9999999999999999.99", "9999999999999999.99"),
    ],
)
def test_price_normalizes_exactly_independently_of_decimal_context(
    amount: str, normalized: str
) -> None:
    with localcontext(prec=1, rounding=ROUND_UP):
        price = RentalPrice(Decimal(amount), Currency.USD, RentalPeriodUnit.MONTH)

    assert str(price.amount) == normalized
    assert not price.is_free
    assert MAX_REPRESENTABLE_AMOUNT == Decimal("9999999999999999.99")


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
        1.0,
        1,
        True,
        "1",
        None,
    ],
)
def test_price_rejects_invalid_amounts(amount: object) -> None:
    with pytest.raises(MoneyValidationError):
        RentalPrice(cast(Decimal, amount), Currency.RUB, RentalPeriodUnit.DAY)


def test_storage_limit_is_technical() -> None:
    with pytest.raises(MoneyValidationError, match="technical"):
        RentalPrice(Decimal("10000000000000000"), Currency.EUR, RentalPeriodUnit.WEEK)


def test_currency_and_period_require_enums() -> None:
    with pytest.raises(MoneyValidationError):
        RentalPrice(Decimal("1"), cast(Currency, "RUB"), RentalPeriodUnit.DAY)
    with pytest.raises(MoneyValidationError):
        RentalPrice(Decimal("1"), Currency.RUB, cast(RentalPeriodUnit, "DAY"))


def test_compare_compatible_prices() -> None:
    free = RentalPrice(Decimal("0"), Currency.RUB, RentalPeriodUnit.DAY)
    paid = RentalPrice(Decimal("1"), Currency.RUB, RentalPeriodUnit.DAY)

    assert free.is_compatible_with(paid)
    assert free.compare(paid) == -1
    assert paid.compare(paid) == 0
    assert paid.compare(free) == 1


@pytest.mark.parametrize(
    "other",
    [
        (Currency.USD, RentalPeriodUnit.DAY),
        (Currency.RUB, RentalPeriodUnit.HOUR),
        None,
    ],
)
def test_incompatible_prices_cannot_be_compared(
    other: tuple[Currency, RentalPeriodUnit] | None,
) -> None:
    price = RentalPrice(Decimal("0"), Currency.RUB, RentalPeriodUnit.DAY)
    candidate = (
        cast(RentalPrice, None) if other is None else RentalPrice(Decimal("0"), *other)
    )

    assert not price.is_compatible_with(candidate)
    with pytest.raises(IncompatiblePriceComparisonError):
        price.compare(candidate)


@pytest.mark.parametrize(
    ("amount", "minimum", "maximum", "expected"),
    [
        ("0", "0", "0.00", True),
        ("0", None, "0", True),
        ("0", "0.01", None, False),
        ("1", "1.00", None, True),
        ("1", None, "0.99", False),
        ("1", "0", "1", True),
        ("1", None, None, True),
    ],
)
def test_price_matches_inclusive_optional_bounds(
    amount: str, minimum: str | None, maximum: str | None, expected: bool
) -> None:
    price = RentalPrice(Decimal(amount), Currency.RUB, RentalPeriodUnit.DAY)
    assert (
        price.matches_bounds(
            currency=Currency.RUB,
            period_unit=RentalPeriodUnit.DAY,
            min_amount=Decimal(minimum) if minimum is not None else None,
            max_amount=Decimal(maximum) if maximum is not None else None,
        )
        is expected
    )


@pytest.mark.parametrize(
    ("currency", "period_unit"),
    [(Currency.EUR, RentalPeriodUnit.DAY), (Currency.RUB, RentalPeriodUnit.WEEK)],
)
def test_incompatible_bounds_do_not_match_free_prices(
    currency: Currency, period_unit: RentalPeriodUnit
) -> None:
    price = RentalPrice(Decimal("0"), Currency.RUB, RentalPeriodUnit.DAY)

    assert not price.matches_bounds(
        currency=currency, period_unit=period_unit, max_amount=Decimal("0.00")
    )


@pytest.mark.parametrize(
    ("minimum", "maximum"),
    [
        (Decimal("1"), Decimal("0")),
        (Decimal("NaN"), None),
        (None, Decimal("Infinity")),
        (None, Decimal("0.001")),
        (Decimal("-1"), None),
        (Decimal("10000000000000000"), None),
        (0.0, None),
        (None, True),
    ],
)
def test_bounds_are_validated_even_when_price_is_incompatible(
    minimum: object, maximum: object
) -> None:
    price = RentalPrice(Decimal("0"), Currency.RUB, RentalPeriodUnit.DAY)

    with pytest.raises(MoneyValidationError):
        price.matches_bounds(
            currency=Currency.EUR,
            period_unit=RentalPeriodUnit.DAY,
            min_amount=cast(Decimal | None, minimum),
            max_amount=cast(Decimal | None, maximum),
        )


def test_bounds_require_currency_and_period_enums() -> None:
    price = RentalPrice(Decimal("0"), Currency.RUB, RentalPeriodUnit.DAY)

    with pytest.raises(MoneyValidationError):
        price.matches_bounds(
            currency=cast(Currency, "RUB"), period_unit=RentalPeriodUnit.DAY
        )
    with pytest.raises(MoneyValidationError):
        price.matches_bounds(
            currency=Currency.RUB, period_unit=cast(RentalPeriodUnit, "DAY")
        )
