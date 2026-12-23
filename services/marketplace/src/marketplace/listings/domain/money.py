"""Exact rental prices and compatible price bounds."""

from dataclasses import dataclass
from decimal import Context, Decimal
from enum import Enum

MAX_REPRESENTABLE_AMOUNT = Decimal("9999999999999999.99")
_ZERO_AMOUNT = Decimal("0.00")
_AMOUNT_QUANTUM = Decimal("0.01")


class MoneyValidationError(ValueError):
    """A price or price bound violates the exact-money rules."""


class IncompatiblePriceComparisonError(ValueError):
    """Price comparison requires the same currency and rental-period unit."""


class Currency(Enum):
    RUB = "RUB"
    USD = "USD"
    EUR = "EUR"


class RentalPeriodUnit(Enum):
    HOUR = "HOUR"
    DAY = "DAY"
    WEEK = "WEEK"
    MONTH = "MONTH"


def normalize_price_amount(amount: Decimal) -> Decimal:
    if type(amount) is not Decimal:
        raise MoneyValidationError("Price amount must be an exact Decimal")
    exponent = amount.as_tuple().exponent
    if not isinstance(exponent, int) or amount < 0:
        raise MoneyValidationError("Price amount must be finite and non-negative")
    if amount > MAX_REPRESENTABLE_AMOUNT:
        raise MoneyValidationError("Price amount exceeds the technical storage limit")
    if exponent < -2:
        raise MoneyValidationError("Price amount must have at most 2 fractional digits")
    if amount.is_zero():
        return _ZERO_AMOUNT
    return amount.quantize(_AMOUNT_QUANTUM, context=Context(prec=18))


def validate_price_unit(currency: Currency, period_unit: RentalPeriodUnit) -> None:
    if not isinstance(currency, Currency):
        raise MoneyValidationError("A supported currency is required")
    if not isinstance(period_unit, RentalPeriodUnit):
        raise MoneyValidationError("A supported rental-period unit is required")


@dataclass(frozen=True, slots=True)
class RentalPrice:
    amount: Decimal
    currency: Currency
    period_unit: RentalPeriodUnit

    def __post_init__(self) -> None:
        validate_price_unit(self.currency, self.period_unit)
        object.__setattr__(self, "amount", normalize_price_amount(self.amount))

    @property
    def is_free(self) -> bool:
        return self.amount == _ZERO_AMOUNT

    def is_compatible_with(self, other: RentalPrice) -> bool:
        return (
            isinstance(other, RentalPrice)
            and self.currency is other.currency
            and self.period_unit is other.period_unit
        )

    def compare(self, other: RentalPrice) -> int:
        if not self.is_compatible_with(other):
            raise IncompatiblePriceComparisonError(
                "Prices must have the same currency and rental-period unit"
            )
        if self.amount < other.amount:
            return -1
        if self.amount > other.amount:
            return 1
        return 0

    def matches_bounds(
        self,
        *,
        currency: Currency,
        period_unit: RentalPeriodUnit,
        min_amount: Decimal | None = None,
        max_amount: Decimal | None = None,
    ) -> bool:
        validate_price_unit(currency, period_unit)
        minimum = None if min_amount is None else normalize_price_amount(min_amount)
        maximum = None if max_amount is None else normalize_price_amount(max_amount)
        if minimum is not None and maximum is not None and minimum > maximum:
            raise MoneyValidationError("Minimum price cannot exceed maximum price")
        return (
            self.currency is currency
            and self.period_unit is period_unit
            and (minimum is None or minimum <= self.amount)
            and (maximum is None or self.amount <= maximum)
        )
