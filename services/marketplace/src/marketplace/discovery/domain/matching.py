"""Viewer-independent matching of current listing content."""

from dataclasses import dataclass

from marketplace.discovery.domain.city_matching import CityFilter
from marketplace.discovery.domain.criteria import (
    SearchCriteria,
    SearchCriteriaValidationError,
)
from marketplace.discovery.domain.location import GeoPoint, ListingLocation
from marketplace.discovery.domain.radius_matching import DistanceCalculator
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    is_publicly_eligible,
)
from marketplace.listings.domain.money import RentalPrice
from marketplace.listings.domain.values import normalize_description, normalize_title


@dataclass(frozen=True, slots=True, repr=False)
class SearchCandidate:
    """Internal snapshot of one listing at its current content version."""

    availability: ListingAvailabilityState
    title: str
    description: str
    price: RentalPrice
    location: ListingLocation

    def __post_init__(self) -> None:
        if not isinstance(self.availability, ListingAvailabilityState):
            raise SearchCriteriaValidationError(
                "Current listing availability is required"
            )
        if not isinstance(self.price, RentalPrice):
            raise SearchCriteriaValidationError("A validated rental price is required")
        if not isinstance(self.location, ListingLocation):
            raise SearchCriteriaValidationError(
                "A validated listing location is required"
            )
        object.__setattr__(self, "title", normalize_title(self.title))
        object.__setattr__(self, "description", normalize_description(self.description))


def matches_listing(
    criteria: SearchCriteria,
    candidate: SearchCandidate | None,
    *,
    calculate: DistanceCalculator = GeoPoint.distance_m_to,
) -> bool:
    """Callers own city selection policy and authorization for their workflow."""
    return evaluate_listing(criteria, candidate, calculate=calculate) is not None


@dataclass(frozen=True, slots=True, repr=False)
class ListingMatch:
    """A match without a radius has no distance band."""

    distance_bucket_km: int | None


def evaluate_listing(
    criteria: SearchCriteria,
    candidate: SearchCandidate | None,
    *,
    calculate: DistanceCalculator,
) -> ListingMatch | None:
    """Keep the band from the very measurement used for radius inclusion."""
    if not isinstance(criteria, SearchCriteria):
        raise SearchCriteriaValidationError("Validated search criteria are required")
    if candidate is None:
        return None
    if not isinstance(candidate, SearchCandidate):
        raise SearchCriteriaValidationError("A validated search candidate is required")
    if not is_publicly_eligible(candidate.availability):
        return None
    if criteria.city_id is not None and not CityFilter(criteria.city_id).matches(
        candidate.location
    ):
        return None
    if not criteria.matches_price(candidate.price):
        return None
    if not criteria.matches_keyword(
        title=candidate.title, description=candidate.description
    ):
        return None
    if criteria.radius is None:
        return ListingMatch(None)
    bucket = criteria.radius.matching_bucket_km(candidate.location, calculate)
    return ListingMatch(bucket) if bucket is not None else None
