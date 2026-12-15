"""Wire models and private-data-safe projections for listing moderation."""

from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict

from marketplace.http.draft_schemas import (
    ContactPreferencesResponse,
    DraftLocationResponse,
    PriceResponse,
)
from marketplace.listings.domain.submission import (
    ListingSubmission,
    ModerationListing,
    SubmittedListingContent,
)


class SubmitListingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    claimed_telegram_user_id: int | None = None


class _ModerationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SubmittedContentResponse(_ModerationResponse):
    title: str
    description: str
    rental_terms: str
    category: str
    price: PriceResponse
    location: DraftLocationResponse
    contact_preferences: ContactPreferencesResponse
    photos: list[str]

    @classmethod
    def from_content(cls, content: SubmittedListingContent) -> Self:
        return cls(
            title=content.title,
            description=content.description,
            rental_terms=content.rental_terms,
            category=content.category.value,
            price=PriceResponse.from_price(content.price),
            location=DraftLocationResponse.from_location(content.location),
            contact_preferences=ContactPreferencesResponse.from_preferences(
                content.contact_preferences
            ),
            photos=list(content.photos),
        )


class ListingSubmissionResponse(_ModerationResponse):
    submission_id: str
    listing_id: str
    owner_user_id: str
    content_version: int
    status: str
    is_public: Literal[False]
    submitted_at: datetime
    content: SubmittedContentResponse

    @classmethod
    def from_submission(cls, submission: ListingSubmission) -> Self:
        return cls(
            submission_id=str(submission.submission_id.value),
            listing_id=str(submission.listing_id.value),
            owner_user_id=str(submission.owner_user_id.value),
            content_version=submission.content_version,
            status=submission.status.value,
            is_public=False,
            submitted_at=submission.submitted_at,
            content=SubmittedContentResponse.from_content(submission.content),
        )


class ModerationListingResponse(_ModerationResponse):
    listing_id: str
    owner_user_id: str
    status: str
    content_version: int
    approved_content_version: int | None
    is_active: bool
    is_restricted: bool
    is_public_eligible: bool
    active_submission_id: str | None
    updated_at: datetime

    @classmethod
    def from_listing(cls, listing: ModerationListing) -> Self:
        active_submission = listing.active_submission_id
        return cls(
            listing_id=str(listing.listing_id.value),
            owner_user_id=str(listing.owner_user_id.value),
            status=listing.status.value,
            content_version=listing.content_version,
            approved_content_version=listing.approved_content_version,
            is_active=listing.is_active,
            is_restricted=listing.is_restricted,
            is_public_eligible=listing.is_public_eligible,
            active_submission_id=str(active_submission.value)
            if active_submission
            else None,
            updated_at=listing.draft.updated_at,
        )


class ListingSubmissionResultResponse(_ModerationResponse):
    listing: ModerationListingResponse
    submission: ListingSubmissionResponse


class ModerationQueueEntryResponse(_ModerationResponse):
    submission: ListingSubmissionResponse
    listing_is_restricted: bool


class ModerationQueueResponse(_ModerationResponse):
    entries: list[ModerationQueueEntryResponse]
