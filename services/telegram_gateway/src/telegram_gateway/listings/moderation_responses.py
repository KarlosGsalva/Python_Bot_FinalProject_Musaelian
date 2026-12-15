from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import datetime, timedelta
from enum import Enum, EnumType
from types import UnionType
from uuid import UUID

from telegram_gateway.listings.draft_contract import GatewayDraftLocation
from telegram_gateway.listings.draft_values import (
    GatewayContactPreferences,
    GatewayListingCategory,
    GatewayPrice,
)


class GatewayModerationSubmissionStatus(Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    WITHDRAWN = "WITHDRAWN"


class GatewayModerationOutcome(Enum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class GatewayListingStatus(Enum):
    DRAFT = "DRAFT"
    PENDING_MODERATION = "PENDING_MODERATION"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class GatewayRejectionReasonCode(Enum):
    INCOMPLETE_OR_UNCLEAR = "INCOMPLETE_OR_UNCLEAR"
    PROHIBITED_ITEM = "PROHIBITED_ITEM"
    MISLEADING_OR_DUPLICATE = "MISLEADING_OR_DUPLICATE"
    INVALID_PRICE_OR_LOCATION = "INVALID_PRICE_OR_LOCATION"
    POLICY_VIOLATION = "POLICY_VIOLATION"
    OTHER = "OTHER"


@dataclass(frozen=True, slots=True)
class GatewaySubmittedContent:
    title: str
    description: str
    rental_terms: str
    category: GatewayListingCategory
    price: GatewayPrice
    location: GatewayDraftLocation
    contact_preferences: GatewayContactPreferences
    photos: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GatewayModerationSubmission:
    submission_id: UUID
    listing_id: UUID
    owner_user_id: UUID
    content_version: int
    status: GatewayModerationSubmissionStatus
    is_public: bool
    submitted_at: datetime
    content: GatewaySubmittedContent


@dataclass(frozen=True, slots=True)
class GatewayModerationQueueEntry:
    submission: GatewayModerationSubmission
    listing_is_restricted: bool


@dataclass(frozen=True, slots=True)
class GatewayModerationListingState:
    listing_id: UUID
    owner_user_id: UUID
    status: GatewayListingStatus
    content_version: int
    approved_content_version: int | None
    is_active: bool
    is_restricted: bool
    is_public_eligible: bool
    active_submission_id: UUID | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class GatewayModerationDecision:
    decision_id: UUID
    submission_id: UUID
    listing_id: UUID
    content_version: int
    moderator_user_id: UUID
    outcome: GatewayModerationOutcome
    reason_code: GatewayRejectionReasonCode | None
    reason_text: str | None
    decided_at: datetime


@dataclass(frozen=True, slots=True)
class GatewayModerationDecisionResult:
    listing: GatewayModerationListingState
    submission: GatewayModerationSubmission
    decision: GatewayModerationDecision


def has_valid_response_fields(value: object, expected: object) -> bool:
    """Check the wire annotations recursively, including values forged after construction."""
    if expected is bool:
        return type(value) is bool
    if expected is int:  # Every required integer field is a content version.
        return type(value) is int and value > 0
    if expected is datetime:
        return isinstance(value, datetime) and value.utcoffset() == timedelta(0)
    if expected is str:
        return isinstance(value, str) and bool(value.strip())
    if expected == tuple[str, ...]:
        return type(value) is tuple and all(type(item) is str for item in value)
    if not isinstance(expected, type | UnionType) or not isinstance(value, expected):
        return False
    draft_values = GatewayPrice | GatewayContactPreferences
    try:
        if isinstance(value, draft_values) and replace(value) != value:
            return False
        if is_dataclass(expected):
            return type(value) is expected and all(
                has_valid_response_fields(getattr(value, item.name), item.type)
                for item in fields(expected)
            )
    except AttributeError, ValueError:
        return False
    enum = expected if isinstance(expected, EnumType) else type(value)
    return not isinstance(enum, EnumType) or any(value is member for member in enum)
