"""Gateway projections and port for authenticated Marketplace listing reads."""

from dataclasses import dataclass
from datetime import datetime
from functools import partial
from itertools import pairwise
from typing import Protocol
from uuid import UUID

from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.listings import lifecycle_response_fields as wire
from telegram_gateway.listings.lifecycle_contract import GatewayEditableListing
from telegram_gateway.listings.moderation_responses import (
    GatewayListingStatus,
    GatewayModerationListingState,
    has_valid_response_fields,
)

OWNER_LISTINGS_DEFAULT_LIMIT = 20
OWNER_LISTINGS_MAX_LIMIT = 50
OWNER_LISTINGS_MAX_OFFSET = 2**63 - 1
is_listing_status = partial(has_valid_response_fields, expected=GatewayListingStatus)


@dataclass(frozen=True, slots=True)
class GatewayOwnerListingSummary(GatewayModerationListingState):
    title: str
    is_ready_for_submission: bool
    created_at: datetime


@dataclass(frozen=True, slots=True)
class GatewayOwnerListingPage:
    listings: tuple[GatewayOwnerListingSummary, ...]
    has_more: bool
    limit: int
    offset: int


class ListingReadGatewayPort(Protocol):
    async def list_own_listings(
        self,
        actor: Actor,
        *,
        status: GatewayListingStatus | None = None,
        limit: int = OWNER_LISTINGS_DEFAULT_LIMIT,
        offset: int = 0,
        correlation_id: str | None = None,
    ) -> GatewayOwnerListingPage: ...
    async def get_own_listing(
        self, actor: Actor, listing_id: UUID, *, correlation_id: str | None = None
    ) -> GatewayEditableListing: ...
    async def get_admin_listing_state(
        self, actor: Actor, listing_id: UUID, *, correlation_id: str | None = None
    ) -> GatewayModerationListingState: ...


def is_valid_pagination(limit: object, offset: object) -> bool:
    return (
        type(limit) is int
        and 1 <= limit <= OWNER_LISTINGS_MAX_LIMIT
        and type(offset) is int
        and 0 <= offset <= OWNER_LISTINGS_MAX_OFFSET
    )


@wire.reject_malformed
def is_valid_owner_listing_summary(summary: object) -> bool:
    return (
        type(summary) is GatewayOwnerListingSummary
        and wire.has_consistent_listing_state(summary)
        and wire.is_nonblank_text(summary.title)
        and type(summary.is_ready_for_submission) is bool
        and has_valid_response_fields(summary.created_at, datetime)
        and summary.created_at <= summary.updated_at
    )


@wire.reject_malformed
def is_valid_owner_listing_page(
    page: object,
    *,
    expected_limit: int | None = None,
    expected_offset: int | None = None,
    expected_status: GatewayListingStatus | None = None,
) -> bool:
    if type(page) is not GatewayOwnerListingPage:
        return False
    items, status = page.listings, expected_status
    if not (
        type(page.has_more) is bool
        and is_valid_pagination(page.limit, page.offset)
        and type(items) is tuple
        and len(items) <= page.limit
        and (not page.has_more or len(items) == page.limit)
        and (expected_limit is None or page.limit == expected_limit)
        and (expected_offset is None or page.offset == expected_offset)
        and (status is None or is_listing_status(status))
    ):
        return False
    order = ((item.created_at, item.listing_id) for item in items)
    return (
        all(is_valid_owner_listing_summary(item) for item in items)
        and (status is None or all(item.status is status for item in items))
        and len({item.listing_id for item in items}) == len(items)
        and len({item.owner_user_id for item in items}) <= 1
        and all(prev > curr for prev, curr in pairwise(order))
    )
