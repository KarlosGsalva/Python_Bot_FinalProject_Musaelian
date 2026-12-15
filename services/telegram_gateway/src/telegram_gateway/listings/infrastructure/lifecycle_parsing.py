"""Decode lifecycle and read responses and prepare validated request data."""

from typing import cast
from uuid import UUID

from telegram_gateway.listings import lifecycle_contract as dto
from telegram_gateway.listings import lifecycle_validation as validate
from telegram_gateway.listings import moderation_responses as mod
from telegram_gateway.listings import read_contract as read
from telegram_gateway.listings.infrastructure.draft_parsing import draft_payload
from telegram_gateway.listings.infrastructure.moderation_parsing import decode_dto

Status = mod.GatewayListingStatus
State = mod.GatewayModerationListingState
Page = read.GatewayOwnerListingPage


def parse_owner_listing_page(
    body: object,
    *,
    expected_limit: int,
    expected_offset: int,
    expected_status: Status | None,
) -> Page:
    page = decode_dto(body, Page)
    if not read.is_valid_owner_listing_page(
        page,
        expected_limit=expected_limit,
        expected_offset=expected_offset,
        expected_status=expected_status,
    ):
        raise ValueError
    return page


def parse_editable_listing(
    body: object, *, expected_listing_id: UUID
) -> dto.GatewayEditableListing:
    listing = decode_dto(body, dto.GatewayEditableListing)
    valid = validate.is_valid_editable_listing(listing)
    if not valid or listing.listing_id != expected_listing_id:
        raise ValueError
    return listing


def parse_admin_listing_state(body: object, *, expected_listing_id: UUID) -> State:
    state = decode_dto(body, State)
    valid = validate.is_valid_listing_state(state)
    if not valid or state.listing_id != expected_listing_id:
        raise ValueError
    return state


def parse_edit_result(
    body: object, *, expected_listing_id: UUID
) -> dto.GatewayListingEditResult:
    result = decode_dto(body, dto.GatewayListingEditResult)
    if not validate.is_valid_edit_result(
        result, expected_listing_id=expected_listing_id
    ):
        raise ValueError
    return result


def parse_withdrawal_result(
    body: object, *, expected_listing_id: UUID
) -> dto.GatewaySubmissionWithdrawalResult:
    result = decode_dto(body, dto.GatewaySubmissionWithdrawalResult)
    if not validate.is_valid_withdrawal_result(
        result, expected_listing_id=expected_listing_id
    ):
        raise ValueError
    return result


def parse_availability_result(
    body: object, *, expected_listing_id: UUID, operation: dto.LifecycleOperation
) -> dto.GatewayAvailabilityChangeResult:
    result = decode_dto(body, dto.GatewayAvailabilityChangeResult)
    if not validate.is_valid_availability_result(
        result, expected_listing_id=expected_listing_id, operation=operation
    ):
        raise ValueError
    return result


def owner_listings_params(
    status: Status | None, limit: int, offset: int
) -> dict[str, str]:
    if not read.is_valid_pagination(limit, offset):
        raise ValueError
    params = {"limit": str(limit), "offset": str(offset)}
    if status is not None:
        if not read.is_listing_status(status):
            raise ValueError
        params["status"] = status.value
    return params


def edit_payload(request: dto.Edit) -> dict[str, object]:
    if not validate.is_valid_edit_request(request):
        raise ValueError
    return cast("dict[str, object]", draft_payload("PATCH", request))


def unpublish_payload(request: dto.Unpublish) -> dict[str, object]:
    if type(request) is not dto.Unpublish:
        raise ValueError
    reason = getattr(request, "reason", None)
    check = validate.is_valid_unpublish_request
    if not check(request, require_reason=reason is not None):
        raise ValueError
    return {} if reason is None else {"reason": reason}


def restriction_payload(request: dto.Restrict) -> dict[str, object]:
    if not validate.is_valid_restriction_request(request):
        raise ValueError
    return {"reason": request.reason}
