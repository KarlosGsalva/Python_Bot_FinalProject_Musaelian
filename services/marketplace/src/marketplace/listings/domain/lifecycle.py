"""Owner edits and listing visibility transitions."""

from dataclasses import replace
from datetime import datetime
from typing import Unpack

from marketplace.discovery.domain.location import ListingLocation
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.draft import ListingDraft, ListingDraftContentUpdates
from marketplace.listings.domain.eligibility import (
    ListingAdminActionId,
    ListingAdminActionKind,
    ListingAdminAuditRecord,
    ListingLifecycleEventIntent,
    ListingLifecycleEventKind,
    ListingStatus,
)
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import (
    LISTING_UNSET,
    ListingUnset,
    ListingValidationError,
    require_listing_utc,
)

_MATERIAL_FIELDS = (
    "title",
    "description",
    "rental_terms",
    "category",
    "price",
    "location",
    "photos",
)


type _AuditedChange = tuple[
    ModerationListing,
    ListingAdminAuditRecord | None,
    ListingLifecycleEventIntent | None,
]


class ListingLifecycleStateError(RuntimeError):
    """The listing's current state disallows the requested operation."""


def _require_transition_time(listing: ModerationListing, at: datetime) -> None:
    if not isinstance(listing, ModerationListing):
        raise ListingValidationError("A validated moderation listing is required")
    require_listing_utc(at)
    if at < listing.draft.updated_at:
        raise ListingValidationError("Lifecycle operation precedes the latest update")


def _event(
    listing: ModerationListing,
    kind: ListingLifecycleEventKind,
    at: datetime,
    audit_id: ListingAdminActionId | None = None,
) -> ListingLifecycleEventIntent:
    return ListingLifecycleEventIntent(
        kind,
        listing.listing_id,
        listing.owner_user_id,
        listing.content_version,
        listing.is_public_eligible,
        at,
        audit_id,
    )


def require_editable_listing(listing: ModerationListing) -> None:
    if listing.status is ListingStatus.PENDING_MODERATION:
        raise ListingLifecycleStateError(
            "Withdraw the pending submission before editing"
        )


def has_material_draft_change(previous: ListingDraft, updated: ListingDraft) -> bool:
    return any(
        getattr(previous, name) != getattr(updated, name) for name in _MATERIAL_FIELDS
    )


def edit_listing_content(
    listing: ModerationListing,
    *,
    updated_at: datetime,
    location: ListingLocation | None | ListingUnset = LISTING_UNSET,
    **changes: Unpack[ListingDraftContentUpdates],
) -> tuple[ModerationListing, bool, ListingLifecycleEventIntent | None]:
    _require_transition_time(listing, updated_at)
    require_editable_listing(listing)
    draft = listing.draft.with_updates(
        updated_at=updated_at, location=location, **changes
    )
    if not has_material_draft_change(listing.draft, draft):
        return replace(listing, draft=draft), False, None
    updated = replace(
        listing,
        draft=draft,
        status=ListingStatus.DRAFT,
        content_version=listing.content_version + 1,
        approved_content_version=None,
        is_active=False,
    )
    if listing.status is not ListingStatus.APPROVED:
        return updated, True, None
    kind = ListingLifecycleEventKind.APPROVAL_INVALIDATED
    return updated, True, _event(updated, kind, updated_at)


def unpublish_listing(
    listing: ModerationListing,
    *,
    unpublished_at: datetime,
    admin_actor_id: UserId | None = None,
    audit_id: ListingAdminActionId | None = None,
    reason: str | None = None,
) -> _AuditedChange:
    _require_transition_time(listing, unpublished_at)
    if listing.status is not ListingStatus.APPROVED:
        raise ListingLifecycleStateError("Only approved listings can be unpublished")
    audit = None
    if admin_actor_id is not None:
        if audit_id is None or reason is None:
            raise ListingValidationError("Administrative audit ID and reason required")
        action = ListingAdminActionKind.ADMIN_UNPUBLISHED
        audit = ListingAdminAuditRecord(
            audit_id, listing.listing_id, admin_actor_id, action, reason, unpublished_at
        )
    elif audit_id is not None or reason is not None:
        raise ListingValidationError("Unexpected administrative audit data")
    if not listing.is_active:
        return listing, None, None
    updated = replace(listing, is_active=False)
    kind = ListingLifecycleEventKind.LISTING_UNPUBLISHED
    return updated, audit, _event(updated, kind, unpublished_at, audit_id)


def republish_listing(
    listing: ModerationListing,
    *,
    republished_at: datetime,
) -> tuple[ModerationListing, ListingLifecycleEventIntent | None]:
    _require_transition_time(listing, republished_at)
    if (
        listing.status is not ListingStatus.APPROVED
        or listing.approved_content_version != listing.content_version
        or listing.is_restricted
    ):
        raise ListingLifecycleStateError(
            "Republication requires current approval and no restriction"
        )
    if listing.is_active:
        return listing, None
    updated = replace(listing, is_active=True)
    return updated, _event(
        updated, ListingLifecycleEventKind.LISTING_REPUBLISHED, republished_at
    )


def set_listing_restriction(
    listing: ModerationListing,
    *,
    restricted: bool,
    audit_id: ListingAdminActionId,
    moderator_user_id: UserId,
    reason: str,
    recorded_at: datetime,
) -> _AuditedChange:
    _require_transition_time(listing, recorded_at)
    if type(restricted) is not bool:
        raise ListingValidationError("Restriction state must be a boolean")
    action = (
        ListingAdminActionKind.RESTRICTION_APPLIED
        if restricted
        else ListingAdminActionKind.RESTRICTION_LIFTED
    )
    event = (
        ListingLifecycleEventKind.RESTRICTION_APPLIED
        if restricted
        else ListingLifecycleEventKind.RESTRICTION_LIFTED
    )
    audit = ListingAdminAuditRecord(
        audit_id, listing.listing_id, moderator_user_id, action, reason, recorded_at
    )
    if listing.is_restricted == restricted:
        return listing, None, None
    updated = replace(listing, is_restricted=restricted)
    return updated, audit, _event(updated, event, recorded_at, audit_id)
