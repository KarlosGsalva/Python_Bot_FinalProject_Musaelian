"""Wire models and private-data-safe projections for listing moderation."""

from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict

from marketplace.http.draft_schemas import (
    ContactPreferencesResponse,
    DraftLocationResponse,
    PriceResponse,
)
from marketplace.listings.application.moderation_ports import ModerationDecisionResult
from marketplace.listings.application.read_ports import AdminListingState
from marketplace.listings.domain.submission import (
    ListingSubmission,
    ModerationListing,
    SubmittedListingContent,
)
from marketplace.listings.domain.values import (
    ListingRejectionReasonCode,
    ModerationDecisionRecord,
)


class SubmitListingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    claimed_telegram_user_id: int | None = None


class ApproveSubmissionRequest(SubmitListingRequest):
    internal_note: str | None = None


class RejectSubmissionRequest(SubmitListingRequest):
    reason_code: Literal[
        "INCOMPLETE_OR_UNCLEAR",
        "PROHIBITED_ITEM",
        "MISLEADING_OR_DUPLICATE",
        "INVALID_PRICE_OR_LOCATION",
        "POLICY_VIOLATION",
        "OTHER",
    ]
    reason_text: str
    internal_note: str | None = None

    def to_reason_code(self) -> ListingRejectionReasonCode:
        return ListingRejectionReasonCode(self.reason_code)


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
        return cls.from_state(listing, listing.draft.updated_at)

    @classmethod
    def from_state(
        cls, listing: AdminListingState | ModerationListing, updated_at: datetime
    ) -> Self:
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
            updated_at=updated_at,
        )


class ListingSubmissionResultResponse(_ModerationResponse):
    listing: ModerationListingResponse
    submission: ListingSubmissionResponse


class SubmissionWithdrawalResultResponse(ListingSubmissionResultResponse):
    """Listing and submission state after the owner withdraws."""


class ModerationDecisionResponse(_ModerationResponse):
    decision_id: str
    submission_id: str
    listing_id: str
    content_version: int
    moderator_user_id: str
    outcome: Literal["APPROVED", "REJECTED"]
    reason_code: str | None
    reason_text: str | None
    decided_at: datetime

    @classmethod
    def from_decision(cls, decision: ModerationDecisionRecord) -> Self:
        reason = decision.reason_code
        return cls(
            decision_id=str(decision.decision_id.value),
            submission_id=str(decision.submission_id.value),
            listing_id=str(decision.listing_id.value),
            content_version=decision.content_version,
            moderator_user_id=str(decision.moderator_user_id.value),
            outcome=decision.outcome.value,
            reason_code=reason.value if reason is not None else None,
            reason_text=decision.reason_text,
            decided_at=decision.decided_at,
        )


class ModerationDecisionResultResponse(ListingSubmissionResultResponse):
    decision: ModerationDecisionResponse

    @classmethod
    def from_result(cls, result: ModerationDecisionResult) -> Self:
        return cls(
            listing=ModerationListingResponse.from_listing(result.listing),
            submission=ListingSubmissionResponse.from_submission(result.submission),
            decision=ModerationDecisionResponse.from_decision(result.decision),
        )


class ModerationQueueEntryResponse(_ModerationResponse):
    submission: ListingSubmissionResponse
    listing_is_restricted: bool


class ModerationQueueResponse(_ModerationResponse):
    entries: list[ModerationQueueEntryResponse]
