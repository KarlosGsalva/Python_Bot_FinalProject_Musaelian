"""Structural request and Marketplace response checks for listing lifecycle operations."""

from dataclasses import replace
from uuid import UUID

from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.profile_contract import GATEWAY_UNSET as Unset
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings import lifecycle_contract as dto
from telegram_gateway.listings import lifecycle_response_fields as wire

Operation = dto.LifecycleOperation
_is_uuid = dto.is_canonical_uuid
KNOWN_SUBMISSION_FIELDS = wire.KNOWN_SUBMISSION_FIELDS
is_valid_marketplace_price = wire.is_valid_marketplace_price
is_valid_marketplace_contact_preferences = wire.is_valid_marketplace_contact_preferences
is_valid_listing_state = wire.is_valid_listing_state
is_valid_editable_listing = wire.is_valid_editable_listing
Price = draft.GatewayPrice
Contact = draft.GatewayContactPreferences
Coords = draft.GatewayCoordinates
Loc = draft.GatewayLocationInput
type DraftValue = Price | Contact | Coords | Loc


@wire.reject_malformed
def is_valid_actor(actor: object) -> bool:
    return type(actor) is Actor and replace(actor) == actor


def _rebuilds(value: DraftValue, expected: type[DraftValue]) -> bool:
    return type(value) is expected and replace(value) == value


def _valid_location(value: Loc) -> bool:
    return (
        _rebuilds(value, Loc)
        and _is_uuid(value.city_id)
        and (value.coordinates is None or _rebuilds(value.coordinates, Coords))
    )


@wire.reject_malformed
def is_valid_edit_request(request: object) -> bool:
    if type(request) is not dto.Edit or replace(request) != request:
        return False
    desc, terms, loc = request.description, request.rental_terms, request.location
    kind, price, prefs = request.category, request.price, request.contact_preferences
    return (
        (request.title is Unset or type(request.title) is str)
        and (desc is Unset or desc is None or type(desc) is str)
        and (terms is Unset or terms is None or type(terms) is str)
        and (kind is Unset or kind is None or wire.is_category(kind))
        and (price is Unset or price is None or wire.shape(price, Price))
        and (loc is Unset or loc is None or _valid_location(loc))
        and (prefs is Unset or wire.shape(prefs, Contact))
        and (request.photos is Unset or wire.is_text_tuple(request.photos))
    )


@wire.reject_malformed
def is_valid_unpublish_request(request: object, *, require_reason: bool) -> bool:
    if type(request) is not dto.Unpublish or not _is_uuid(request.listing_id):
        return False
    ok = (request.reason is not None) if require_reason else (request.reason is None)
    return replace(request) == request and ok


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
        and listing.status is not wire.Status.PENDING_MODERATION
        and type(material) is type(invalidated) is bool
        and (not material or listing.status is wire.Status.DRAFT)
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
        and listing.status is wire.Status.DRAFT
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
    unpublished = listing.status is wire.Status.APPROVED and not listing.is_active
    audited = (audit is not None) is result.changed
    return {
        Operation.OWNER_UNPUBLISH: unpublished and audit is None,
        Operation.ADMIN_UNPUBLISH: unpublished and audited,
        Operation.REPUBLISH: listing.is_public_eligible and audit is None,
        Operation.RESTRICT: listing.is_restricted and audited,
        Operation.UNRESTRICT: not listing.is_restricted and audited,
    }.get(operation, False)
