"""Authenticated owner listing reads and minimal administrative state."""

import re
from dataclasses import dataclass
from datetime import datetime

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict

from marketplace.http.draft_schemas import PriceResponse, parse_uuid
from marketplace.http.lifecycle_schemas import EditableListingResponse
from marketplace.http.moderation_schemas import ModerationListingResponse
from marketplace.http.security import trusted_actor
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.listings.application import read_ports
from marketplace.listings.application.reads import ListingReadService
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.values import ListingId, ListingValidationError

_PAGE_PARAMETERS = {"status", "limit", "offset"}
_ASCII_INTEGER = re.compile(r"0|[1-9][0-9]{0,18}")


class OwnerListingSummaryResponse(ModerationListingResponse):
    title: str
    is_ready_for_submission: bool
    category: str | None
    price: PriceResponse | None
    city_id: str | None
    created_at: datetime


class OwnerListingPageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    listings: list[OwnerListingSummaryResponse]
    has_more: bool
    limit: int
    offset: int


def _summary_response(
    summary: read_ports.OwnerListingSummary,
) -> OwnerListingSummaryResponse:
    return OwnerListingSummaryResponse(
        **ModerationListingResponse.from_state(
            summary, summary.updated_at
        ).model_dump(),
        title=summary.title,
        is_ready_for_submission=summary.is_ready_for_submission,
        category=summary.category.value if summary.category is not None else None,
        price=PriceResponse.from_price(summary.price)
        if summary.price is not None
        else None,
        city_id=str(summary.city_id.value) if summary.city_id is not None else None,
        created_at=summary.created_at,
    )


def _page_query(request: Request) -> tuple[ListingStatus | None, int, int]:
    params = request.query_params
    if len(params.multi_items()) != len(params) or params.keys() - _PAGE_PARAMETERS:
        raise ListingValidationError("Unexpected or repeated query parameter")
    try:
        status = ListingStatus(params["status"]) if "status" in params else None
    except ValueError:
        raise ListingValidationError("Invalid listing status") from None
    limit = _integer(params.get("limit", str(read_ports.OWNER_LISTINGS_DEFAULT_LIMIT)))
    offset = _integer(params.get("offset", "0"))
    read_ports.validate_owner_listing_page(limit, offset)
    return status, limit, offset


def _integer(value: str) -> int:
    if _ASCII_INTEGER.fullmatch(value) is None:
        raise ListingValidationError("Invalid pagination parameter")
    return int(value)


@dataclass(slots=True)
class ListingReadEndpoints:
    settings: MarketplaceHttpSettings
    service: ListingReadService

    async def list_owner(self, request: Request) -> OwnerListingPageResponse:
        actor = trusted_actor(request.headers)
        status, limit, offset = _page_query(request)
        page = await self.service.list_own_listings(
            actor=actor,
            required_versions=self.settings.required_legal_versions,
            status=status,
            limit=limit,
            offset=offset,
        )
        return OwnerListingPageResponse(
            listings=[_summary_response(summary) for summary in page.listings],
            has_more=page.has_more,
            limit=page.limit,
            offset=page.offset,
        )

    async def get_owner(
        self, listing_id: str, request: Request
    ) -> EditableListingResponse:
        listing = await self.service.get_own_listing(
            actor=trusted_actor(request.headers),
            listing_id=ListingId(parse_uuid(listing_id)),
            required_versions=self.settings.required_legal_versions,
        )
        return EditableListingResponse.from_listing(listing)

    async def get_admin(
        self, listing_id: str, request: Request
    ) -> ModerationListingResponse:
        state = await self.service.get_admin_listing_state(
            actor=trusted_actor(request.headers),
            listing_id=ListingId(parse_uuid(listing_id)),
            required_versions=self.settings.required_legal_versions,
        )
        return ModerationListingResponse.from_state(state, state.updated_at)


def install_listing_read_routes(
    app: FastAPI, settings: MarketplaceHttpSettings, service: ListingReadService | None
) -> None:
    if service is None:
        return
    endpoints = ListingReadEndpoints(settings, service)
    app.get("/api/v1/listings")(endpoints.list_owner)
    app.get("/api/v1/listings/{listing_id}")(endpoints.get_owner)
    app.get("/api/v1/moderation/listings/{listing_id}")(endpoints.get_admin)
