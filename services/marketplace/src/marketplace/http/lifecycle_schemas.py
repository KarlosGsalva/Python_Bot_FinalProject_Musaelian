"""Wire models and private-data-safe listing lifecycle projections."""

from datetime import datetime
from typing import Self

from pydantic import BaseModel, ConfigDict

from marketplace.http.draft_schemas import (
    ContactPreferencesResponse,
    DraftLocationResponse,
    PriceResponse,
)
from marketplace.http.moderation_schemas import (
    ModerationListingResponse,
    SubmitListingRequest,
)
from marketplace.listings.application.lifecycle_ports import (
    ListingAvailabilityChangeResult,
    ListingEditResult,
)
from marketplace.listings.domain.submission import ModerationListing


class UnpublishListingRequest(SubmitListingRequest):
    reason: str | None = None


class ListingRestrictionRequest(SubmitListingRequest):
    reason: str


class EditableListingResponse(ModerationListingResponse):
    is_ready_for_submission: bool
    missing_submission_fields: list[str]
    title: str
    description: str | None
    rental_terms: str | None
    category: str | None
    price: PriceResponse | None
    location: DraftLocationResponse | None
    contact_preferences: ContactPreferencesResponse
    photos: list[str]
    created_at: datetime

    @classmethod
    def from_listing(cls, listing: ModerationListing) -> Self:
        draft = listing.draft
        return cls(
            **ModerationListingResponse.from_listing(listing).model_dump(),
            is_ready_for_submission=draft.is_ready_for_submission,
            missing_submission_fields=list(draft.missing_submission_fields()),
            title=draft.title,
            description=draft.description,
            rental_terms=draft.rental_terms,
            category=draft.category.value if draft.category else None,
            price=PriceResponse.from_price(draft.price) if draft.price else None,
            location=DraftLocationResponse.from_location(draft.location)
            if draft.location
            else None,
            contact_preferences=ContactPreferencesResponse.from_preferences(
                draft.contact_preferences
            ),
            photos=list(draft.photos),
            created_at=draft.created_at,
        )


class ListingEditResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    listing: EditableListingResponse
    is_material_change: bool
    approval_invalidated: bool

    @classmethod
    def from_result(cls, result: ListingEditResult) -> Self:
        return cls(
            listing=EditableListingResponse.from_listing(result.listing),
            is_material_change=result.is_material_change,
            approval_invalidated=result.event_intent is not None,
        )


class ListingAvailabilityChangeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    listing: ModerationListingResponse
    changed: bool
    audit_id: str | None

    @classmethod
    def from_result(cls, result: ListingAvailabilityChangeResult) -> Self:
        audit = result.audit_record
        return cls(
            listing=ModerationListingResponse.from_listing(result.listing),
            changed=result.event_intent is not None,
            audit_id=str(audit.audit_id.value) if audit is not None else None,
        )
