"""Structural request and Marketplace response checks for listing lifecycle operations."""

from dataclasses import replace
from uuid import UUID

from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.profile_contract import GATEWAY_UNSET as Unset
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings import lifecycle_contract as dto
from telegram_gateway.listings import lifecycle_response_fields as wire
from telegram_gateway.listings.lifecycle_contract import LifecycleOperation as Operation
from telegram_gateway.listings.lifecycle_contract import is_canonical_uuid as _is_uuid

Status = wire.Status
KNOWN_SUBMISSION_FIELDS = wire.KNOWN_SUBMISSION_FIELDS
is_valid_marketplace_price = wire.is_valid_marketplace_price
is_valid_marketplace_contact_preferences = wire.is_valid_marketplace_contact_preferences
is_valid_listing_state = wire.is_valid_listing_state
is_valid_editable_listing = wire.is_valid_editable_listing


@wire.reject_malformed
def is_valid_actor(actor: object) -> bool:
    return type(actor) is Actor and replace(actor) == actor


Price = draft.GatewayPrice
Contact = draft.GatewayContactPreferences
Coordinates = draft.GatewayCoordinates
Location = draft.GatewayLocationInput
type DraftValue = Price | Contact | Coordinates | Location


def _rebuilds(value: DraftValue, expected: type[DraftValue]) -> bool:
    return type(value) is expected and replace(value) == value


@wire.reject_malformed
def is_valid_edit_request(request: object) -> bool:
    if type(request) is not dto.Edit:
        return False
    kind, price, prefs = request.category, request.price, request.contact_preferences
    location, photos = request.location, request.photos
    if isinstance(location, Location):
        if not (_rebuilds(location, Location) and _is_uuid(location.city_id)):
            return False
        coords = location.coordinates
        if coords is not None and not _rebuilds(coords, Coordinates):
            return False
    # The draft constructor already checks which fields may be None or unset.
    return (
        replace(request) == request
        and (kind is Unset or kind is None or wire.is_category(kind))
        and (not isinstance(price, Price) or _rebuilds(price, Price))
        and (prefs is Unset or _rebuilds(prefs, Contact))
        and (photos is Unset or wire.is_text_tuple(photos))
    )


@wire.reject_malformed
def is_valid_unpublish_request(request: object, *, require_reason: bool) -> bool:
    if type(request) is not dto.Unpublish or not _is_uuid(request.listing_id):
        return False
    reason = request.reason
    matches_mode = (reason is not None) if require_reason else (reason is None)
    return replace(request) == request and matches_mode


@wire.reject_malformed
def is_valid_restriction_request(request: object) -> bool:
    if type(request) is not dto.Restrict:
        return False
    return _is_uuid(request.listing_id) and replace(request) == request


@wire.reject_malformed
def is_valid_edit_result(result: object, *, expected_listing_id: UUID) -> bool:
    if type(result) is not dto.GatewayListingEditResult:
        return False
    listing = result.listing
    material, invalidated = result.is_material_change, result.approval_invalidated
    return (
        is_valid_editable_listing(listing)
        and listing.listing_id == expected_listing_id
        and listing.status is not Status.PENDING_MODERATION
        and type(material) is type(invalidated) is bool
        and (not material or listing.status is Status.DRAFT)
        and (not invalidated or material)
    )


@wire.reject_malformed
def is_valid_withdrawal_result(result: object, *, expected_listing_id: UUID) -> bool:
    if type(result) is not dto.GatewaySubmissionWithdrawalResult:
        return False
    listing, submission = result.listing, result.submission
    return (
        is_valid_listing_state(listing)
        and wire.is_withdrawn(submission)
        and listing.listing_id == submission.listing_id == expected_listing_id
        and listing.owner_user_id == submission.owner_user_id
        and listing.content_version == submission.content_version
        and listing.status is Status.DRAFT
        and listing.updated_at >= submission.submitted_at
    )


@wire.reject_malformed
def is_valid_availability_result(
    result: object, *, expected_listing_id: UUID, operation: Operation
) -> bool:
    if type(result) is not dto.GatewayAvailabilityChangeResult:
        return False
    listing, audit = result.listing, result.audit_id
    if not (
        type(operation) is Operation
        and is_valid_listing_state(listing)
        and listing.listing_id == expected_listing_id
        and type(result.changed) is bool
        and (audit is None or _is_uuid(audit))
    ):
        return False
    unpublished = listing.status is Status.APPROVED and not listing.is_active
    audited = (audit is not None) is result.changed
    return {
        Operation.OWNER_UNPUBLISH: unpublished and audit is None,
        Operation.ADMIN_UNPUBLISH: unpublished and audited,
        Operation.REPUBLISH: listing.is_public_eligible and audit is None,
        Operation.RESTRICT: listing.is_restricted and audited,
        Operation.UNRESTRICT: not listing.is_restricted and audited,
    }.get(operation, False)
