"""Version-specific listing moderation submissions and lifecycle state."""

from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum

from marketplace.discovery.domain.location import ListingLocation
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
    is_publicly_eligible,
)
from marketplace.listings.domain.money import RentalPrice
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactPreferences,
    ListingId,
    ListingValidationError,
    normalize_description,
    normalize_photos,
    normalize_rental_terms,
    normalize_title,
    require_listing_utc,
)
from marketplace.listings.domain.values import (
    SubmissionId as SubmissionId,
)


class ListingSubmissionStateError(RuntimeError):
    """The listing is not in a state that permits a new moderation submission."""


class SubmissionStatus(Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    WITHDRAWN = "WITHDRAWN"


@dataclass(frozen=True, slots=True)
class SubmittedListingContent:
    """Validated, immutable content snapshot for a single moderation submission."""

    title: str
    description: str
    rental_terms: str
    category: ListingCategory
    price: RentalPrice
    location: ListingLocation
    contact_preferences: ListingContactPreferences
    photos: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.category, ListingCategory):
            raise ListingValidationError("A supported listing category is required")
        if not isinstance(self.price, RentalPrice):
            raise ListingValidationError("A validated rental price is required")
        if not isinstance(self.location, ListingLocation):
            raise ListingValidationError("A validated listing location is required")
        if not isinstance(self.contact_preferences, ListingContactPreferences):
            raise ListingValidationError("Validated contact preferences are required")
        object.__setattr__(self, "title", normalize_title(self.title))
        object.__setattr__(self, "description", normalize_description(self.description))
        object.__setattr__(
            self, "rental_terms", normalize_rental_terms(self.rental_terms)
        )
        object.__setattr__(self, "photos", normalize_photos(self.photos))

    @classmethod
    def from_draft(cls, draft: ListingDraft) -> SubmittedListingContent:
        if not isinstance(draft, ListingDraft):
            raise ListingValidationError("A validated listing draft is required")
        if (
            draft.description is None
            or draft.rental_terms is None
            or draft.category is None
            or draft.price is None
            or draft.location is None
        ):
            raise ListingValidationError("Required submission fields are missing")
        return cls(
            title=draft.title,
            description=draft.description,
            rental_terms=draft.rental_terms,
            category=draft.category,
            price=draft.price,
            location=draft.location,
            contact_preferences=draft.contact_preferences,
            photos=draft.photos,
        )


@dataclass(frozen=True, slots=True)
class ListingSubmission:
    submission_id: SubmissionId
    listing_id: ListingId
    owner_user_id: UserId
    content_version: int
    content: SubmittedListingContent
    status: SubmissionStatus
    submitted_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.submission_id, SubmissionId):
            raise ListingValidationError("A validated submission ID is required")
        if not isinstance(self.listing_id, ListingId):
            raise ListingValidationError("A validated listing ID is required")
        if not isinstance(self.owner_user_id, UserId):
            raise ListingValidationError("A validated owner user ID is required")
        if type(self.content_version) is not int or self.content_version < 1:
            raise ListingValidationError("Content version must be a positive integer")
        if not isinstance(self.content, SubmittedListingContent):
            raise ListingValidationError("Validated submission content is required")
        if not isinstance(self.status, SubmissionStatus):
            raise ListingValidationError("A valid submission status is required")
        require_listing_utc(self.submitted_at)

    @property
    def is_public(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class ModerationListing:
    """Listing content paired with authoritative moderation and availability state."""

    draft: ListingDraft
    status: ListingStatus = ListingStatus.DRAFT
    content_version: int = 1
    approved_content_version: int | None = None
    is_active: bool = False
    is_restricted: bool = False
    active_submission_id: SubmissionId | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.draft, ListingDraft):
            raise ListingValidationError("A validated listing draft is required")
        self.availability()
        if self.status is not ListingStatus.APPROVED and self.is_active:
            raise ListingValidationError("Only approved listings can be active")
        if self.status is ListingStatus.PENDING_MODERATION:
            if not isinstance(self.active_submission_id, SubmissionId):
                raise ListingValidationError("Pending listing requires a submission ID")
        elif self.active_submission_id is not None:
            raise ListingValidationError("Only pending listings have a submission ID")

    @property
    def listing_id(self) -> ListingId:
        return self.draft.listing_id

    @property
    def owner_user_id(self) -> UserId:
        return self.draft.owner_user_id

    def availability(self) -> ListingAvailabilityState:
        return ListingAvailabilityState(
            listing_id=self.draft.listing_id,
            status=self.status,
            content_version=self.content_version,
            approved_content_version=self.approved_content_version,
            is_active=self.is_active,
            is_restricted=self.is_restricted,
        )

    @property
    def is_public_eligible(self) -> bool:
        return is_publicly_eligible(self.availability())

    def submit(
        self, *, submission_id: SubmissionId, submitted_at: datetime
    ) -> tuple[ModerationListing, ListingSubmission]:
        if not isinstance(submission_id, SubmissionId):
            raise ListingValidationError("A validated submission ID is required")
        require_listing_utc(submitted_at)
        if submitted_at < self.draft.updated_at:
            raise ListingValidationError("Submission precedes the latest update")
        if self.status not in (ListingStatus.DRAFT, ListingStatus.REJECTED):
            raise ListingSubmissionStateError("Listing cannot be submitted")
        submission = ListingSubmission(
            submission_id,
            self.listing_id,
            self.owner_user_id,
            self.content_version,
            SubmittedListingContent.from_draft(self.draft),
            SubmissionStatus.PENDING,
            submitted_at,
        )
        updated = replace(
            self,
            draft=replace(self.draft, updated_at=submitted_at),
            status=ListingStatus.PENDING_MODERATION,
            approved_content_version=None,
            is_active=False,
            active_submission_id=submission_id,
        )
        return updated, submission
