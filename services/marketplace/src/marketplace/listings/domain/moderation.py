"""Audit and event intent for version-specific listing moderation."""

from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum

from marketplace.identity.domain.values import UserId
from marketplace.listings.domain import values
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.submission import (
    ListingSubmission,
    ModerationListing,
    SubmissionId,
    SubmissionStatus,
)
from marketplace.listings.domain.values import (
    ListingId,
    ListingValidationError,
    require_listing_utc,
)

ModerationDecisionId = values.ModerationDecisionId
ListingRejectionReasonCode = values.ListingRejectionReasonCode
ModerationDecisionOutcome = values.ModerationDecisionOutcome
ModerationDecisionRecord = values.ModerationDecisionRecord


class ModerationConflictError(RuntimeError):
    """The requested submission is no longer the current pending submission."""


class SelfModerationDeniedError(PermissionError):
    """A listing owner cannot moderate their own submission."""


class SubmissionNotFoundError(LookupError):
    """The requested moderation submission does not exist."""


class ModerationEventKind(Enum):
    LISTING_APPROVED = "LISTING_APPROVED"
    LISTING_REJECTED = "LISTING_REJECTED"


@dataclass(frozen=True, slots=True)
class ModerationEventIntent:
    kind: ModerationEventKind
    decision_id: ModerationDecisionId
    submission_id: SubmissionId
    listing_id: ListingId
    owner_user_id: UserId
    content_version: int
    occurred_at: datetime
    is_public_eligible: bool
    reason_code: ListingRejectionReasonCode | None = None
    reason_text: str | None = None

    def __post_init__(self) -> None:
        require_listing_utc(self.occurred_at)


type ModerationTransition = tuple[
    ModerationListing,
    ListingSubmission,
    ModerationDecisionRecord,
    ModerationEventIntent,
]


def is_current_pending_submission(
    listing: ModerationListing, submission: ListingSubmission
) -> bool:
    return (
        listing.status is ListingStatus.PENDING_MODERATION
        and submission.status is SubmissionStatus.PENDING
        and listing.listing_id == submission.listing_id
        and listing.active_submission_id == submission.submission_id
        and listing.content_version == submission.content_version
        and listing.owner_user_id == submission.owner_user_id
    )


def _close_submission(
    listing: ModerationListing,
    submission: ListingSubmission,
    at: datetime,
    status: SubmissionStatus,
) -> tuple[ModerationListing, ListingSubmission]:
    if not isinstance(listing, ModerationListing) or not isinstance(
        submission, ListingSubmission
    ):
        raise ListingValidationError("A validated listing and submission are required")
    if not is_current_pending_submission(listing, submission):
        raise ModerationConflictError("Submission is no longer current and pending")
    require_listing_utc(at)
    if at < max(submission.submitted_at, listing.draft.updated_at):
        raise ListingValidationError("Action precedes submission or listing update")
    approved = status is SubmissionStatus.APPROVED
    listing_status = (
        ListingStatus.DRAFT
        if status is SubmissionStatus.WITHDRAWN
        else ListingStatus(status.value)
    )
    return replace(
        listing,
        draft=replace(listing.draft, updated_at=at),
        status=listing_status,
        approved_content_version=submission.content_version if approved else None,
        is_active=approved,
        active_submission_id=None,
    ), replace(submission, status=status)


def _decision_result(
    listing: ModerationListing,
    submission: ListingSubmission,
    decision: ModerationDecisionRecord,
) -> ModerationTransition:
    if decision.moderator_user_id == listing.owner_user_id:
        raise SelfModerationDeniedError("Owners cannot moderate their own submissions")
    event = ModerationEventIntent(
        ModerationEventKind[f"LISTING_{decision.outcome.name}"],
        decision.decision_id,
        decision.submission_id,
        decision.listing_id,
        listing.owner_user_id,
        decision.content_version,
        decision.decided_at,
        listing.is_public_eligible,
        decision.reason_code,
        decision.reason_text,
    )
    return listing, submission, decision, event


def approve_listing_submission(
    listing: ModerationListing,
    submission: ListingSubmission,
    *,
    decision_id: ModerationDecisionId,
    moderator_user_id: UserId,
    decided_at: datetime,
    internal_note: str | None = None,
) -> ModerationTransition:
    updated, closed = _close_submission(
        listing, submission, decided_at, SubmissionStatus.APPROVED
    )
    decision = ModerationDecisionRecord(
        decision_id,
        submission.submission_id,
        submission.listing_id,
        submission.content_version,
        moderator_user_id,
        ModerationDecisionOutcome.APPROVED,
        decided_at,
        internal_note=internal_note,
    )
    return _decision_result(updated, closed, decision)


def reject_listing_submission(
    listing: ModerationListing,
    submission: ListingSubmission,
    *,
    decision_id: ModerationDecisionId,
    moderator_user_id: UserId,
    decided_at: datetime,
    reason_code: ListingRejectionReasonCode,
    reason_text: str,
    internal_note: str | None = None,
) -> ModerationTransition:
    updated, closed = _close_submission(
        listing, submission, decided_at, SubmissionStatus.REJECTED
    )
    decision = ModerationDecisionRecord(
        decision_id,
        submission.submission_id,
        submission.listing_id,
        submission.content_version,
        moderator_user_id,
        ModerationDecisionOutcome.REJECTED,
        decided_at,
        reason_code,
        reason_text,
        internal_note,
    )
    return _decision_result(updated, closed, decision)


def withdraw_listing_submission(
    listing: ModerationListing,
    submission: ListingSubmission,
    *,
    withdrawn_at: datetime,
) -> tuple[ModerationListing, ListingSubmission]:
    return _close_submission(
        listing, submission, withdrawn_at, SubmissionStatus.WITHDRAWN
    )
