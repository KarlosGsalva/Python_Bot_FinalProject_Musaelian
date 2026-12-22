"""Ports, DTOs, and errors for Marketplace moderation notification revalidation."""

import re
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from unicodedata import category as unicode_category
from uuid import UUID

from marketplace.listings.domain import values as listing_values

MAX_INT32 = 2**31 - 1
MAX_INT64 = 2**63 - 1
_CODE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_REJECTION_CODES = frozenset(
    code.value for code in listing_values.ListingRejectionReasonCode
)


class RevalidationValidationError(ValueError):
    """Invalid notification revalidation request or contract value."""


class RevalidationStorageUnavailableError(RuntimeError):
    """Temporary Marketplace database failure during revalidation."""


class CorruptedRevalidationStateError(RuntimeError):
    """Inconsistent or corrupted authoritative Marketplace persistence state."""


class NotificationCategory(StrEnum):
    LISTING_MODERATION_APPROVED = "listing.moderation.approved.v1"
    LISTING_MODERATION_REJECTED = "listing.moderation.rejected.v1"


def validate_listing_title(value: object) -> str | None:
    if type(value) is not str:
        return None
    try:
        return listing_values.normalize_title(value)
    except listing_values.ListingValidationError:
        return None


def is_valid_rejection_code(value: object) -> bool:
    return type(value) is str and value in _REJECTION_CODES


def validate_rejection_text(value: object) -> str | None:
    if type(value) is not str or any(
        unicode_category(ch) in {"Cc", "Zl", "Zp", "Cs"} for ch in value
    ):
        return None
    stripped = value.strip()
    return stripped if 3 <= len(stripped) <= 500 else None


def _require(condition: bool, message: str = "Invalid revalidation data") -> None:
    if not condition:
        raise RevalidationValidationError(message)


def _validate_identity(obj: RevalidationRequest | RevalidationDecision) -> None:
    _require(
        type(obj.event_id) is UUID
        and isinstance(obj.notification_category, NotificationCategory)
        and type(obj.recipient_user_id) is UUID
        and type(obj.target_entity_id) is UUID
        and type(obj.content_version) is int
        and 1 <= obj.content_version <= MAX_INT32
    )


@dataclass(frozen=True, slots=True)
class RevalidationRequest:
    event_id: UUID
    notification_category: NotificationCategory
    recipient_user_id: UUID
    target_entity_id: UUID
    content_version: int

    def __post_init__(self) -> None:
        _validate_identity(self)


@dataclass(frozen=True, slots=True)
class ModerationRevalidationContext:
    listing_title: str = field(repr=False)
    is_public_eligible: bool | None = None
    rejection_reason_code: str | None = None
    rejection_reason_text: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        title = validate_listing_title(self.listing_title)
        _require(title is not None)
        object.__setattr__(self, "listing_title", title)
        if self.is_public_eligible is not None:
            _require(
                type(self.is_public_eligible) is bool
                and self.rejection_reason_code is None
                and self.rejection_reason_text is None
            )
            return
        reason = validate_rejection_text(self.rejection_reason_text)
        _require(
            is_valid_rejection_code(self.rejection_reason_code) and reason is not None
        )
        object.__setattr__(self, "rejection_reason_text", reason)


@dataclass(frozen=True, slots=True)
class RevalidationDecision:
    event_id: UUID
    notification_category: NotificationCategory
    recipient_user_id: UUID
    target_entity_id: UUID
    content_version: int
    deliverable: bool
    reason_code: str | None = None
    telegram_user_id: int | None = field(default=None, repr=False)
    context: ModerationRevalidationContext | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _validate_identity(self)
        _require(type(self.deliverable) is bool)
        if self.deliverable:
            ctx = self.context
            is_approved = (
                self.notification_category
                is NotificationCategory.LISTING_MODERATION_APPROVED
            )
            _require(
                self.reason_code is None
                and type(self.telegram_user_id) is int
                and 1 <= self.telegram_user_id <= MAX_INT64
                and isinstance(ctx, ModerationRevalidationContext)
                and (ctx.is_public_eligible is not None) is is_approved
            )
            return
        code = self.reason_code
        _require(
            type(code) is str
            and bool(_CODE_RE.fullmatch(code))
            and self.telegram_user_id is None
            and self.context is None
        )


@dataclass(frozen=True, slots=True, repr=False)
class ModerationRevalidationSnapshot:
    outbox_event_id: UUID
    outbox_event_type: str
    outbox_aggregate_type: str
    outbox_aggregate_id: UUID
    outbox_routing_key: str
    outbox_payload: Mapping[str, object]
    decision_id: UUID | None
    decision_submission_id: UUID | None
    decision_listing_id: UUID | None
    decision_content_version: int | None
    decision_outcome: str | None
    decision_reason_code: str | None
    decision_reason_text: str | None
    submission_id: UUID | None
    submission_listing_id: UUID | None
    submission_owner_user_id: UUID | None
    submission_content_version: int | None
    submission_status: str | None
    submission_title: str | None
    listing_id: UUID | None
    listing_owner_user_id: UUID | None
    listing_title: str | None
    listing_status: str | None
    listing_content_version: int | None
    listing_approved_content_version: int | None
    listing_is_active: bool | None
    listing_is_restricted: bool | None
    user_id: UUID | None
    telegram_user_id: int | None
    current_terms_version: str | None
    current_terms_accepted_at: datetime | None
    current_privacy_version: str | None
    current_privacy_acknowledged_at: datetime | None


class NotificationRevalidationReadRepository(Protocol):
    async def get_moderation_snapshot(
        self, event_id: UUID
    ) -> ModerationRevalidationSnapshot | None: ...


class NotificationRevalidationUnitOfWork(
    AbstractAsyncContextManager["NotificationRevalidationUnitOfWork"], Protocol
):
    @property
    def revalidation(self) -> NotificationRevalidationReadRepository: ...
