"""Authoritative LST-005 public listing eligibility policy."""

from dataclasses import dataclass
from enum import Enum

from marketplace.listings.domain.values import ListingId, ListingValidationError


class ListingStatus(Enum):
    DRAFT = "DRAFT"
    PENDING_MODERATION = "PENDING_MODERATION"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class PublicEligibilityFailure(Enum):
    NOT_FOUND = "NOT_FOUND"
    INACTIVE = "INACTIVE"
    NOT_APPROVED = "NOT_APPROVED"
    STALE_APPROVAL = "STALE_APPROVAL"
    RESTRICTED = "RESTRICTED"


def _require_version(value: int, *, name: str) -> None:
    if type(value) is not int or value < 1:
        raise ListingValidationError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class ListingAvailabilityState:
    listing_id: ListingId
    status: ListingStatus
    content_version: int
    approved_content_version: int | None = None
    is_active: bool = False
    is_restricted: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.listing_id, ListingId):
            raise ListingValidationError("A validated listing ID is required")
        if not isinstance(self.status, ListingStatus):
            raise ListingValidationError("A valid listing status is required")
        _require_version(self.content_version, name="Content version")
        if self.approved_content_version is not None:
            _require_version(
                self.approved_content_version, name="Approved content version"
            )
            if self.approved_content_version > self.content_version:
                raise ListingValidationError(
                    "Approved version cannot exceed current content version"
                )
        if type(self.is_active) is not bool or type(self.is_restricted) is not bool:
            raise ListingValidationError("Availability flags must be booleans")


@dataclass(frozen=True, slots=True)
class PublicEligibilityResult:
    is_eligible: bool
    reasons: tuple[PublicEligibilityFailure, ...]

    def __post_init__(self) -> None:
        if type(self.is_eligible) is not bool:
            raise ListingValidationError("Eligibility flag must be a boolean")
        if not isinstance(self.reasons, tuple) or not all(
            isinstance(reason, PublicEligibilityFailure) for reason in self.reasons
        ):
            raise ListingValidationError("Eligibility reasons must be failure enums")
        if self.is_eligible != (not self.reasons):
            raise ListingValidationError(
                "Eligibility flag and failure reasons disagree"
            )


def evaluate_public_eligibility(
    state: ListingAvailabilityState | None,
) -> PublicEligibilityResult:
    """Apply the single authoritative LST-005 public eligibility rule."""
    if state is None:
        return PublicEligibilityResult(False, (PublicEligibilityFailure.NOT_FOUND,))
    if not isinstance(state, ListingAvailabilityState):
        raise ListingValidationError("A validated availability state is required")
    reasons: list[PublicEligibilityFailure] = []
    if not state.is_active:
        reasons.append(PublicEligibilityFailure.INACTIVE)
    if state.approved_content_version is None:
        reasons.append(PublicEligibilityFailure.NOT_APPROVED)
    elif state.approved_content_version != state.content_version:
        reasons.append(PublicEligibilityFailure.STALE_APPROVAL)
    elif state.status is not ListingStatus.APPROVED:
        reasons.append(PublicEligibilityFailure.NOT_APPROVED)
    if state.is_restricted:
        reasons.append(PublicEligibilityFailure.RESTRICTED)
    return PublicEligibilityResult(not reasons, tuple(reasons))


def is_publicly_eligible(state: ListingAvailabilityState | None) -> bool:
    return evaluate_public_eligibility(state).is_eligible
