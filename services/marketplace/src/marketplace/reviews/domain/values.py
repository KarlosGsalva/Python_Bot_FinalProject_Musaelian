"""Review value objects, categories, targets, and strict validators."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from uuid import UUID, SafeUUID

from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.values import ListingId


class ReviewValidationError(ValueError):
    """A public review read request or value violates approved rules."""


class InvalidReviewReadResultError(RuntimeError):
    """An authoritative review query snapshot is malformed or inconsistent."""


def require_review_version(value: int, *, name: str) -> int:
    if type(value) is not int or value < 1:
        raise ReviewValidationError(f"{name} must be a positive integer")
    return value


def require_review_utc(timestamp: datetime) -> datetime:
    if type(timestamp) is not datetime or timestamp.tzinfo is not UTC:
        raise ReviewValidationError("Review timestamps must use UTC")
    return timestamp


def require_strict_bool(value: bool, *, name: str) -> bool:
    if type(value) is not bool:
        raise ReviewValidationError(f"{name} must be a boolean")
    return value


def _is_canonical_uuid(value: object) -> bool:
    if type(value) is not UUID:
        return False
    raw_int = getattr(value, "int", None)
    return (
        type(raw_int) is int
        and 0 <= raw_int < (1 << 128)
        and type(getattr(value, "is_safe", None)) is SafeUUID
    )


@dataclass(frozen=True, slots=True)
class ReviewId:
    value: UUID

    def __post_init__(self) -> None:
        if not _is_canonical_uuid(self.value):
            raise ReviewValidationError("Review ID must be a UUID")


def is_canonical_uuid_id(
    value: object, id_type: type[ReviewId | ListingId | UserId]
) -> bool:
    return type(value) is id_type and _is_canonical_uuid(getattr(value, "value", None))


@dataclass(frozen=True, slots=True)
class ReviewRating:
    """Whole-star rating from 1 to 5 (REV-003)."""

    value: int

    def __post_init__(self) -> None:
        if type(self.value) is not int or not 1 <= self.value <= 5:
            raise ReviewValidationError("Review rating must be an integer from 1 to 5")


class PublicReviewCategory(Enum):
    """Public review categories; private bot feedback is excluded (REV-009)."""

    LISTING = "LISTING"
    OWNER_REPUTATION = "OWNER_REPUTATION"
    RENTER_REPUTATION = "RENTER_REPUTATION"


class ReputationReviewCategory(Enum):
    """Contextual user reputation categories kept strictly separate (REV-012)."""

    OWNER_REPUTATION = "OWNER_REPUTATION"
    RENTER_REPUTATION = "RENTER_REPUTATION"


@dataclass(frozen=True, slots=True)
class ListingReviewTarget:
    listing_id: ListingId

    def __post_init__(self) -> None:
        if not is_canonical_uuid_id(self.listing_id, ListingId):
            raise ReviewValidationError("A validated listing ID is required")


@dataclass(frozen=True, slots=True)
class ReputationReviewTarget:
    category: ReputationReviewCategory
    subject_user_id: UserId

    def __post_init__(self) -> None:
        if type(self.category) is not ReputationReviewCategory:
            raise ReviewValidationError("A supported reputation category is required")
        if not is_canonical_uuid_id(self.subject_user_id, UserId):
            raise ReviewValidationError("A validated subject user ID is required")


type PublicReviewTarget = ListingReviewTarget | ReputationReviewTarget


class RentalConfirmationMethod(Enum):
    """Affirmative confirmation methods; administrative rejection excluded (REV-006)."""

    UNILATERAL = "UNILATERAL"
    MUTUAL = "MUTUAL"
    TIMEOUT_BASED = "TIMEOUT_BASED"
    ADMINISTRATIVE = "ADMINISTRATIVE"


class PublicReviewModerationStatus(Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class PublicReviewVisibility(Enum):
    VISIBLE = "VISIBLE"
    NOT_VISIBLE = "NOT_VISIBLE"
    UNRESOLVED = "UNRESOLVED"


@dataclass(frozen=True, slots=True, repr=False)
class ReviewContentVersion:
    """Immutable version-bound public review content.

    content_version is strictly a technical version identifier for REV-004/005
    consistency and confers no automatic DSP-010 dispute-window renewal (OQ-024).
    text is kept verbatim (no invented length rules); Gateway handles escaping.
    """

    content_version: int
    rating: ReviewRating
    text: str

    def __post_init__(self) -> None:
        require_review_version(self.content_version, name="Content version")
        if type(self.rating) is not ReviewRating:
            raise ReviewValidationError("A validated review rating is required")
        if type(self.text) is not str:
            raise ReviewValidationError("Review text must be a string")
