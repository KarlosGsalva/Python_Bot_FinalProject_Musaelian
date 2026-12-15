from dataclasses import dataclass, field
from typing import Literal, Protocol
from unicodedata import category
from uuid import UUID

from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings import moderation_responses as responses
from telegram_gateway.listings.draft_values import parse_uuid

GatewayListingStatus = responses.GatewayListingStatus
GatewayModerationDecision = responses.GatewayModerationDecision
GatewayModerationDecisionResult = responses.GatewayModerationDecisionResult
GatewayModerationListingState = responses.GatewayModerationListingState
GatewayModerationOutcome = responses.GatewayModerationOutcome
GatewayModerationQueueEntry = responses.GatewayModerationQueueEntry
GatewayModerationSubmission = responses.GatewayModerationSubmission
GatewayModerationSubmissionStatus = responses.GatewayModerationSubmissionStatus
GatewayRejectionReasonCode = responses.GatewayRejectionReasonCode
GatewaySubmittedContent = responses.GatewaySubmittedContent

type ModerationInputField = Literal[
    "submission_id", "reason_code", "reason_text", "internal_note"
]


class ModerationInputError(ValueError):
    def __init__(self, field: ModerationInputField) -> None:
        super().__init__(field)
        self.field = field


def parse_submission_id(value: UUID | str) -> UUID:
    try:
        return parse_uuid(value)
    except ValueError:
        raise ModerationInputError("submission_id") from None


def _clean_text(value: object, *, note: bool) -> str:
    name: ModerationInputField = "internal_note" if note else "reason_text"
    if not isinstance(value, str):
        raise ModerationInputError(name)
    if note:
        value = value.replace("\r\n", "\n").replace("\r", "\n")
    allowed = "\n\t" if note else ""
    if any(
        category(char) in {"Cc", "Zl", "Zp", "Cs"} and char not in allowed
        for char in value
    ):
        raise ModerationInputError(name)
    value = value.strip()
    minimum, maximum = (1, 1000) if note else (3, 500)
    if not minimum <= len(value) <= maximum:
        raise ModerationInputError(name)
    return value


@dataclass(frozen=True, slots=True)
class GatewayApproveSubmissionRequest:
    submission_id: UUID
    internal_note: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.submission_id, UUID):
            raise ModerationInputError("submission_id")
        if self.internal_note is not None:
            note = _clean_text(self.internal_note, note=True)
            object.__setattr__(self, "internal_note", note)


@dataclass(frozen=True, slots=True)
class GatewayRejectSubmissionRequest:
    submission_id: UUID
    reason_code: GatewayRejectionReasonCode
    reason_text: str
    internal_note: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.submission_id, UUID):
            raise ModerationInputError("submission_id")
        if not isinstance(self.reason_code, GatewayRejectionReasonCode):
            raise ModerationInputError("reason_code")
        reason = _clean_text(self.reason_text, note=False)
        object.__setattr__(self, "reason_text", reason)
        if self.internal_note is not None:
            note = _clean_text(self.internal_note, note=True)
            object.__setattr__(self, "internal_note", note)


def is_pending_queue_entry(entry: object) -> bool:
    return (
        isinstance(entry, GatewayModerationQueueEntry)
        and responses.has_valid_response_fields(entry, GatewayModerationQueueEntry)
        and entry.submission.is_public is False
        and entry.submission.status is GatewayModerationSubmissionStatus.PENDING
    )


def _matches_outcome(
    result: GatewayModerationDecisionResult, outcome: GatewayModerationOutcome
) -> bool:
    listing, decision = result.listing, result.decision
    if outcome is GatewayModerationOutcome.APPROVED:
        eligible = listing.is_active and not listing.is_restricted
        return (
            type(listing.approved_content_version) is int
            and listing.approved_content_version == listing.content_version
            and decision.reason_code is None
            and decision.reason_text is None
            and listing.is_public_eligible is eligible
        )
    return (
        listing.approved_content_version is None
        and listing.is_active is False
        and listing.is_public_eligible is False
        and isinstance(decision.reason_code, GatewayRejectionReasonCode)
        and bool(_clean_text(decision.reason_text, note=False))
    )


def is_valid_decision_result(
    result: object,
    *,
    expected_submission_id: UUID,
    expected_outcome: GatewayModerationOutcome,
) -> bool:
    if not isinstance(
        result, GatewayModerationDecisionResult
    ) or not responses.has_valid_response_fields(
        result, GatewayModerationDecisionResult
    ):
        return False
    listing, submission, decision = result.listing, result.submission, result.decision
    version = submission.content_version
    status = decision.outcome.value
    try:
        return (
            submission.submission_id == decision.submission_id == expected_submission_id
            and listing.listing_id == submission.listing_id == decision.listing_id
            and listing.owner_user_id == submission.owner_user_id
            and listing.content_version == version == decision.content_version
            and decision.outcome is expected_outcome
            and listing.status.value == status == submission.status.value
            and submission.is_public is False
            and listing.active_submission_id is None
            and decision.moderator_user_id != listing.owner_user_id
            and _matches_outcome(result, expected_outcome)
        )
    except ModerationInputError:
        return False


class ListingModerationGatewayPort(Protocol):
    """Raise GatewayContractError for unsuccessful moderation operations."""

    async def list_queue(
        self, actor: Actor, *, correlation_id: str | None = None
    ) -> tuple[GatewayModerationQueueEntry, ...]: ...

    async def approve_submission(
        self,
        actor: Actor,
        request: GatewayApproveSubmissionRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayModerationDecisionResult: ...

    async def reject_submission(
        self,
        actor: Actor,
        request: GatewayRejectSubmissionRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayModerationDecisionResult: ...
