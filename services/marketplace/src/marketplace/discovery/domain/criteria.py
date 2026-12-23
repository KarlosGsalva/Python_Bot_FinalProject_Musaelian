"""Shared search criteria and exact rental-price matching."""

from dataclasses import dataclass
from decimal import Decimal

from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    is_publicly_eligible,
)
from marketplace.listings.domain.money import (
    Currency,
    MoneyValidationError,
    RentalPeriodUnit,
    RentalPrice,
    normalize_price_amount,
    validate_price_unit,
)


class SearchCriteriaValidationError(ValueError):
    """Search criteria or candidate price inputs violate approved matching rules."""


def _normalize_optional_bound(amount: Decimal | None) -> Decimal | None:
    if amount is None:
        return None
    try:
        return normalize_price_amount(amount)
    except MoneyValidationError as exc:
        raise SearchCriteriaValidationError(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class PriceFilter:
    """Validated exact currency/period filter with optional inclusive price bounds."""

    currency: Currency
    period_unit: RentalPeriodUnit
    min_amount: Decimal | None = None
    max_amount: Decimal | None = None

    def __post_init__(self) -> None:
        try:
            validate_price_unit(self.currency, self.period_unit)
        except MoneyValidationError as exc:
            raise SearchCriteriaValidationError(str(exc)) from exc
        minimum = _normalize_optional_bound(self.min_amount)
        maximum = _normalize_optional_bound(self.max_amount)
        if minimum is not None and maximum is not None and minimum > maximum:
            raise SearchCriteriaValidationError(
                "Minimum price cannot exceed maximum price"
            )
        object.__setattr__(self, "min_amount", minimum)
        object.__setattr__(self, "max_amount", maximum)

    @classmethod
    def from_optional(
        cls,
        *,
        currency: Currency | None = None,
        period_unit: RentalPeriodUnit | None = None,
        min_amount: Decimal | None = None,
        max_amount: Decimal | None = None,
    ) -> PriceFilter | None:
        if (
            currency is None
            and period_unit is None
            and min_amount is None
            and max_amount is None
        ):
            return None
        if currency is None or period_unit is None:
            raise SearchCriteriaValidationError(
                "Price filtering requires both currency and rental-period unit"
            )
        return cls(
            currency=currency,
            period_unit=period_unit,
            min_amount=min_amount,
            max_amount=max_amount,
        )

    def matches(self, price: RentalPrice) -> bool:
        if not isinstance(price, RentalPrice):
            raise SearchCriteriaValidationError("A validated rental price is required")
        return price.matches_bounds(
            currency=self.currency,
            period_unit=self.period_unit,
            min_amount=self.min_amount,
            max_amount=self.max_amount,
        )


@dataclass(frozen=True, slots=True)
class SearchCriteria:
    """Shared viewer-independent search criteria for discovery and saved searches."""

    price: PriceFilter | None = None

    def __post_init__(self) -> None:
        if self.price is not None and not isinstance(self.price, PriceFilter):
            raise SearchCriteriaValidationError(
                "Price filter must be a validated PriceFilter"
            )

    @property
    def is_unfiltered(self) -> bool:
        return self.price is None

    def matches_price(self, price: RentalPrice) -> bool:
        if not isinstance(price, RentalPrice):
            raise SearchCriteriaValidationError("A validated rental price is required")
        if self.price is None:
            return True
        return self.price.matches(price)


def matches_eligible_price_criteria(
    criteria: SearchCriteria,
    *,
    availability: ListingAvailabilityState | None,
    price: RentalPrice | None,
) -> bool:
    """Apply canonical LST-005 eligibility and shared price-criteria matching."""
    if not isinstance(criteria, SearchCriteria):
        raise SearchCriteriaValidationError("Validated search criteria are required")
    if availability is not None and not isinstance(
        availability, ListingAvailabilityState
    ):
        raise SearchCriteriaValidationError(
            "A validated listing availability state is required"
        )
    if price is not None and not isinstance(price, RentalPrice):
        raise SearchCriteriaValidationError("A validated rental price is required")
    if not is_publicly_eligible(availability) or price is None:
        return False
    return criteria.matches_price(price)
