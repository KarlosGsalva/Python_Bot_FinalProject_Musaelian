"""Gateway wire contracts for authenticated listing lifecycle operations."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Literal, Protocol
from unicodedata import category
from uuid import UUID, SafeUUID

from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings import moderation_responses as moderation
from telegram_gateway.listings.draft_values import parse_uuid

LifecycleOperation = Enum(
    "LifecycleOperation",
    "EDIT WITHDRAW OWNER_UNPUBLISH ADMIN_UNPUBLISH REPUBLISH RESTRICT UNRESTRICT",
)


type LifecycleInputField = Literal["listing_id", "reason"]


class LifecycleInputError(ValueError):
    def __init__(self, field: LifecycleInputField) -> None:
        super().__init__(field)
        self.field = field


def is_canonical_uuid(value: object) -> bool:
    integer = getattr(value, "int", None) if type(value) is UUID else None
    valid_int = type(integer) is int and 0 <= integer < 2**128
    return valid_int and type(getattr(value, "is_safe", None)) is SafeUUID


def parse_listing_id(value: UUID | str) -> UUID:
    try:
        parsed = parse_uuid(value)
    except ValueError:
        raise LifecycleInputError("listing_id") from None
    if not is_canonical_uuid(parsed):
        raise LifecycleInputError("listing_id")
    return parsed


def _clean_reason(value: object) -> str:
    if not isinstance(value, str) or any(
        category(char) in {"Cc", "Zl", "Zp", "Cs"} for char in value
    ):
        raise LifecycleInputError("reason")
    reason = value.strip()
    if not 1 <= len(reason) <= 500:
        raise LifecycleInputError("reason")
    return reason


@dataclass(frozen=True, slots=True)
class GatewayUnpublishListingRequest:
    listing_id: UUID
    reason: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not is_canonical_uuid(self.listing_id):
            raise LifecycleInputError("listing_id")
        if self.reason is not None:
            object.__setattr__(self, "reason", _clean_reason(self.reason))


@dataclass(frozen=True, slots=True)
class GatewayListingRestrictionRequest:
    listing_id: UUID
    reason: str = field(repr=False)

    def __post_init__(self) -> None:
        if not is_canonical_uuid(self.listing_id):
            raise LifecycleInputError("listing_id")
        object.__setattr__(self, "reason", _clean_reason(self.reason))


@dataclass(frozen=True, slots=True)
class GatewayEditableListing(moderation.GatewayModerationListingState):
    is_ready_for_submission: bool
    missing_submission_fields: tuple[str, ...]
    title: str
    description: str | None
    rental_terms: str | None
    category: draft.GatewayListingCategory | None
    price: draft.GatewayPrice | None
    location: draft.GatewayDraftLocation | None
    contact_preferences: draft.GatewayContactPreferences
    photos: tuple[str, ...]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class GatewayListingEditResult:
    listing: GatewayEditableListing
    is_material_change: bool
    approval_invalidated: bool


@dataclass(frozen=True, slots=True)
class GatewaySubmissionWithdrawalResult:
    listing: moderation.GatewayModerationListingState
    submission: moderation.GatewayModerationSubmission


@dataclass(frozen=True, slots=True)
class GatewayAvailabilityChangeResult:
    listing: moderation.GatewayModerationListingState
    changed: bool
    audit_id: UUID | None


Text = str | None
Unpublish = GatewayUnpublishListingRequest
Restrict = GatewayListingRestrictionRequest
Edit = draft.GatewayEditDraftRequest


class ListingLifecycleGatewayPort(Protocol):
    """Raise GatewayContractError for unsuccessful lifecycle operations."""

    async def edit_listing(
        self,
        actor: Actor,
        listing_id: UUID,
        request: Edit,
        *,
        correlation_id: Text = None,
    ) -> GatewayListingEditResult: ...
    async def withdraw_submission(
        self, actor: Actor, listing_id: UUID, *, correlation_id: Text = None
    ) -> GatewaySubmissionWithdrawalResult: ...
    async def unpublish_listing(
        self, actor: Actor, request: Unpublish, *, correlation_id: Text = None
    ) -> GatewayAvailabilityChangeResult: ...
    async def republish_listing(
        self, actor: Actor, listing_id: UUID, *, correlation_id: Text = None
    ) -> GatewayAvailabilityChangeResult: ...
    async def restrict_listing(
        self, actor: Actor, request: Restrict, *, correlation_id: Text = None
    ) -> GatewayAvailabilityChangeResult: ...
    async def unrestrict_listing(
        self, actor: Actor, request: Restrict, *, correlation_id: Text = None
    ) -> GatewayAvailabilityChangeResult: ...
