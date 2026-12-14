"""Authoritative public eligibility and attributable visibility records."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from unicodedata import category
from uuid import UUID

from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.values import (
    ListingId,
    ListingValidationError,
    require_listing_utc,
)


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


@dataclass(frozen=True, slots=True)
class ListingAdminActionId:
    value: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.value, UUID):
            raise ListingValidationError("Administrative action ID must be a UUID")


class ListingAdminActionKind(Enum):
    ADMIN_UNPUBLISHED = "ADMIN_UNPUBLISHED"
    RESTRICTION_APPLIED = "RESTRICTION_APPLIED"
    RESTRICTION_LIFTED = "RESTRICTION_LIFTED"


class ListingLifecycleEventKind(Enum):
    APPROVAL_INVALIDATED = "APPROVAL_INVALIDATED"
    LISTING_UNPUBLISHED = "LISTING_UNPUBLISHED"
    LISTING_REPUBLISHED = "LISTING_REPUBLISHED"
    RESTRICTION_APPLIED = "RESTRICTION_APPLIED"
    RESTRICTION_LIFTED = "RESTRICTION_LIFTED"


def _require_ids(listing_id: ListingId, user_id: UserId) -> None:
    if not isinstance(listing_id, ListingId) or not isinstance(user_id, UserId):
        raise ListingValidationError("Validated listing and user IDs are required")


@dataclass(frozen=True, slots=True)
class ListingAdminAuditRecord:
    audit_id: ListingAdminActionId
    listing_id: ListingId
    actor_user_id: UserId
    action: ListingAdminActionKind
    reason: str = field(repr=False)
    recorded_at: datetime

    def __post_init__(self) -> None:
        _require_ids(self.listing_id, self.actor_user_id)
        if not isinstance(self.audit_id, ListingAdminActionId):
            raise ListingValidationError(
                "A validated administrative action ID is required"
            )
        if not isinstance(self.action, ListingAdminActionKind):
            raise ListingValidationError("A valid administrative action is required")
        if not isinstance(self.reason, str) or any(
            category(char) in {"Cc", "Zl", "Zp", "Cs"} for char in self.reason
        ):
            raise ListingValidationError(
                "Administrative reason must be single-line text"
            )
        reason = self.reason.strip()
        if not 1 <= len(reason) <= 500:
            raise ListingValidationError(
                "Administrative reason must have 1–500 characters"
            )
        object.__setattr__(self, "reason", reason)
        require_listing_utc(self.recorded_at)


@dataclass(frozen=True, slots=True)
class ListingLifecycleEventIntent:
    kind: ListingLifecycleEventKind
    listing_id: ListingId
    owner_user_id: UserId
    content_version: int
    is_public_eligible: bool
    occurred_at: datetime
    audit_id: ListingAdminActionId | None = None

    def __post_init__(self) -> None:
        _require_ids(self.listing_id, self.owner_user_id)
        if not isinstance(self.kind, ListingLifecycleEventKind):
            raise ListingValidationError("A valid lifecycle event kind is required")
        _require_version(self.content_version, name="Content version")
        if type(self.is_public_eligible) is not bool:
            raise ListingValidationError("Public eligibility must be a boolean")
        if self.audit_id is not None and not isinstance(
            self.audit_id, ListingAdminActionId
        ):
            raise ListingValidationError(
                "A validated administrative action ID is required"
            )
        require_listing_utc(self.occurred_at)
