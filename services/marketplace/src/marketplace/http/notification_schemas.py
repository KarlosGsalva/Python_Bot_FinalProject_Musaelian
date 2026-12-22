"""Strict wire schemas for internal notification delivery revalidation."""

from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from marketplace.listings.application.revalidation_ports import (
    MAX_INT32,
    NotificationCategory,
    RevalidationDecision,
    RevalidationRequest,
    RevalidationValidationError,
)

type CategoryLiteral = Literal[
    "listing.moderation.approved.v1",
    "listing.moderation.rejected.v1",
]


def _parse_canonical_uuid(value: str) -> UUID:
    try:
        parsed = UUID(value)
    except ValueError:
        raise RevalidationValidationError("Invalid UUID") from None
    if str(parsed) != value:
        raise RevalidationValidationError("Non-canonical UUID")
    return parsed


class NotificationRevalidationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    event_id: str
    notification_category: CategoryLiteral
    recipient_user_id: str
    target_entity_id: str
    content_version: int = Field(ge=1, le=MAX_INT32)

    def to_command(self) -> RevalidationRequest:
        return RevalidationRequest(
            event_id=_parse_canonical_uuid(self.event_id),
            notification_category=NotificationCategory(self.notification_category),
            recipient_user_id=_parse_canonical_uuid(self.recipient_user_id),
            target_entity_id=_parse_canonical_uuid(self.target_entity_id),
            content_version=self.content_version,
        )


class ApprovedModerationContextResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    listing_title: str
    is_public_eligible: bool


class RejectedModerationContextResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    listing_title: str
    rejection_reason_code: str
    rejection_reason_text: str


type ModerationContextResponse = (
    ApprovedModerationContextResponse | RejectedModerationContextResponse
)


def _context_from_decision(
    decision: RevalidationDecision,
) -> ModerationContextResponse | None:
    ctx = decision.context
    if ctx is None:
        return None
    if ctx.is_public_eligible is not None:
        return ApprovedModerationContextResponse(
            listing_title=ctx.listing_title,
            is_public_eligible=ctx.is_public_eligible,
        )
    if ctx.rejection_reason_code is None or ctx.rejection_reason_text is None:
        raise RevalidationValidationError("Incomplete rejection context")
    return RejectedModerationContextResponse(
        listing_title=ctx.listing_title,
        rejection_reason_code=ctx.rejection_reason_code,
        rejection_reason_text=ctx.rejection_reason_text,
    )


class NotificationRevalidationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    event_id: str
    notification_category: CategoryLiteral
    recipient_user_id: str
    target_entity_id: str
    content_version: int
    deliverable: bool
    reason_code: str | None
    telegram_user_id: int | None
    context: ModerationContextResponse | None

    @classmethod
    def from_decision(cls, decision: RevalidationDecision) -> Self:
        category: CategoryLiteral = (
            "listing.moderation.approved.v1"
            if decision.notification_category
            is NotificationCategory.LISTING_MODERATION_APPROVED
            else "listing.moderation.rejected.v1"
        )
        return cls(
            event_id=str(decision.event_id),
            notification_category=category,
            recipient_user_id=str(decision.recipient_user_id),
            target_entity_id=str(decision.target_entity_id),
            content_version=decision.content_version,
            deliverable=decision.deliverable,
            reason_code=decision.reason_code,
            telegram_user_id=decision.telegram_user_id,
            context=_context_from_decision(decision),
        )
