"""Shared search criteria for keyword, city, radius and rental-price matching."""

from dataclasses import dataclass
from decimal import Decimal
from unicodedata import category, normalize

from marketplace.discovery.domain.location import CityId
from marketplace.discovery.domain.radius_matching import RadiusFilter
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
from marketplace.listings.domain.values import (
    ListingValidationError,
    normalize_description,
    normalize_title,
)


class SearchCriteriaValidationError(ValueError):
    """Search criteria or candidate inputs violate approved matching rules."""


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


def normalize_keyword_text(text: str) -> str:
    """Apply the authoritative SRC-003 Unicode keyword normalization."""
    folded = normalize("NFC", text).casefold()
    composed = normalize("NFC", folded).replace("ё", "е")
    return " ".join(composed.split())


@dataclass(frozen=True, slots=True, init=False)
class KeywordFilter:
    """Unique literal tokens in order of first occurrence."""

    tokens: tuple[str, ...]

    def __init__(self, raw: str) -> None:
        if not isinstance(raw, str) or len(raw) > 256:
            raise SearchCriteriaValidationError(
                "Keyword must be a string of at most 256 characters"
            )
        if any(category(char) in {"Cc", "Zl", "Zp", "Cs"} for char in raw):
            raise SearchCriteriaValidationError(
                "Keyword contains a forbidden character"
            )
        normalized = normalize_keyword_text(raw)
        if not 2 <= len(normalized) <= 100:
            raise SearchCriteriaValidationError(
                "Normalized keyword must have 2 to 100 characters"
            )
        tokens = normalized.split(" ")
        if len(tokens) > 8:
            raise SearchCriteriaValidationError("Keyword exceeds eight tokens")
        object.__setattr__(self, "tokens", tuple(dict.fromkeys(tokens)))


@dataclass(frozen=True, slots=True)
class SearchCriteria:
    """Shared viewer-independent search criteria for discovery and saved searches."""

    price: PriceFilter | None = None
    keyword: KeywordFilter | None = None
    radius: RadiusFilter | None = None
    city_id: CityId | None = None

    def __post_init__(self) -> None:
        if self.price is not None and not isinstance(self.price, PriceFilter):
            raise SearchCriteriaValidationError(
                "Price filter must be a validated PriceFilter"
            )

        if self.keyword is not None and not isinstance(self.keyword, KeywordFilter):
            raise SearchCriteriaValidationError(
                "Keyword filter must be a validated KeywordFilter"
            )

        if self.city_id is not None and not isinstance(self.city_id, CityId):
            raise SearchCriteriaValidationError("A validated city ID is required")

        if self.radius is not None and not isinstance(self.radius, RadiusFilter):
            raise SearchCriteriaValidationError(
                "Radius filter must be a validated RadiusFilter"
            )

    @property
    def is_unfiltered(self) -> bool:
        return (
            self.price is None
            and self.keyword is None
            and self.radius is None
            and self.city_id is None
        )

    def matches_keyword(self, *, title: str, description: str) -> bool:
        try:
            title = normalize_title(title)
            description = normalize_description(description)
        except ListingValidationError as exc:
            raise SearchCriteriaValidationError(str(exc)) from exc

        if self.keyword is None:
            return True
        normalized_title = normalize_keyword_text(title)
        normalized_description = normalize_keyword_text(description)
        return all(
            token in normalized_title or token in normalized_description
            for token in self.keyword.tokens
        )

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
    """Check only LST-005 eligibility and price, independent of other filters."""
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
