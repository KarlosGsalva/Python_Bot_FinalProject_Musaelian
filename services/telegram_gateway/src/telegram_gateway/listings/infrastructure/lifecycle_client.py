"""Authenticated HTTP client for Marketplace listing reads and lifecycle commands."""

from collections.abc import Callable
from functools import partial
from types import TracebackType
from typing import Self
from uuid import UUID

import httpx

from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.listings import lifecycle_contract as dto
from telegram_gateway.listings import moderation_responses as mod
from telegram_gateway.listings import read_contract as read
from telegram_gateway.listings.infrastructure import lifecycle_parsing as wire
from telegram_gateway.listings.infrastructure import lifecycle_transport as http
from telegram_gateway.listings.infrastructure.lifecycle_transport import (
    LifecycleRequest,
)

Actor = dto.Actor
Op = dto.LifecycleOperation
Availability = dto.GatewayAvailabilityChangeResult
_BASE = "/api/v1/listings"
_DETAIL = _BASE + "/{listing_id}"
_ADMIN = "/api/v1/moderation/listings/{listing_id}"
Transport = httpx.AsyncBaseTransport
type Text = str | None


def _listing_request[T](
    method: str,
    path: str,
    listing_id: UUID,
    decode: Callable[..., T],
    payload: dict[str, object] | None = None,
) -> LifecycleRequest[T]:
    if not dto.is_canonical_uuid(listing_id):
        raise ValueError
    url = path.format(listing_id=listing_id)
    parse = partial(decode, expected_listing_id=listing_id)
    return LifecycleRequest(method, url, parse, payload=payload)


def _availability(
    path: str, listing_id: UUID, operation: Op, payload: dict[str, object]
) -> LifecycleRequest[Availability]:
    decode = partial(wire.parse_availability_result, operation=operation)
    return _listing_request("POST", path, listing_id, decode, payload)


def _unpublish(request: dto.Unpublish) -> LifecycleRequest[Availability]:
    payload = wire.unpublish_payload(request)
    operation = Op.ADMIN_UNPUBLISH if payload else Op.OWNER_UNPUBLISH
    return _availability(_DETAIL + "/unpublish", request.listing_id, operation, payload)


def _restriction(
    action: str, operation: Op, request: dto.Restrict
) -> LifecycleRequest[Availability]:
    payload = wire.restriction_payload(request)
    return _availability(f"{_ADMIN}/{action}", request.listing_id, operation, payload)


class HttpListingLifecycleGatewayClient(
    dto.ListingLifecycleGatewayPort, read.ListingReadGatewayPort
):
    def __init__(
        self, settings: MarketplaceClientSettings, *, transport: Transport | None = None
    ) -> None:
        if transport is None:
            transport = httpx.AsyncHTTPTransport(retries=0)
        self._client = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=settings.timeout_seconds,
            follow_redirects=False,
            transport=transport,
            event_hooks={"response": [http.discard_redirect_target]},
            headers={
                "Authorization": f"Bearer {settings.service_token}",
                "Accept": "application/json",
            },
        )
        self._send = partial(http.send_lifecycle_request, self._client)

    async def __aenter__(self) -> Self:
        await self._client.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._client.__aexit__(exc_type, exc, traceback)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def list_own_listings(
        self,
        actor: Actor,
        *,
        status: mod.GatewayListingStatus | None = None,
        limit: int = read.OWNER_LISTINGS_DEFAULT_LIMIT,
        offset: int = 0,
        correlation_id: Text = None,
    ) -> read.GatewayOwnerListingPage:
        def prepare() -> LifecycleRequest[read.GatewayOwnerListingPage]:
            params = wire.owner_listings_params(status, limit, offset)
            decode = partial(
                wire.parse_owner_listing_page,
                expected_limit=limit,
                expected_offset=offset,
                expected_status=status,
            )
            return LifecycleRequest("GET", _BASE, decode, params=params)

        return await self._send("list_own_listings", actor, correlation_id, prepare)

    async def get_own_listing(
        self, actor: Actor, listing_id: UUID, *, correlation_id: Text = None
    ) -> dto.GatewayEditableListing:
        prepare = partial(
            _listing_request, "GET", _DETAIL, listing_id, wire.parse_editable_listing
        )
        return await self._send("get_own_listing", actor, correlation_id, prepare)

    async def get_admin_listing_state(
        self, actor: Actor, listing_id: UUID, *, correlation_id: Text = None
    ) -> mod.GatewayModerationListingState:
        decode = wire.parse_admin_listing_state
        prepare = partial(_listing_request, "GET", _ADMIN, listing_id, decode)
        return await self._send(
            "get_admin_listing_state", actor, correlation_id, prepare
        )

    async def edit_listing(
        self,
        actor: Actor,
        listing_id: UUID,
        request: dto.Edit,
        *,
        correlation_id: Text = None,
    ) -> dto.GatewayListingEditResult:
        def prepare() -> LifecycleRequest[dto.GatewayListingEditResult]:
            payload = wire.edit_payload(request)
            decode = wire.parse_edit_result
            return _listing_request("PATCH", _DETAIL, listing_id, decode, payload)

        return await self._send("edit_listing", actor, correlation_id, prepare)

    async def withdraw_submission(
        self, actor: Actor, listing_id: UUID, *, correlation_id: Text = None
    ) -> dto.GatewaySubmissionWithdrawalResult:
        path = _DETAIL + "/submissions/withdraw"
        decode = wire.parse_withdrawal_result
        prepare = partial(_listing_request, "POST", path, listing_id, decode, {})
        return await self._send("withdraw_submission", actor, correlation_id, prepare)

    async def unpublish_listing(
        self, actor: Actor, request: dto.Unpublish, *, correlation_id: Text = None
    ) -> Availability:
        prepare = partial(_unpublish, request)
        return await self._send("unpublish_listing", actor, correlation_id, prepare)

    async def republish_listing(
        self, actor: Actor, listing_id: UUID, *, correlation_id: Text = None
    ) -> Availability:
        prepare = partial(
            _availability, _DETAIL + "/republish", listing_id, Op.REPUBLISH, {}
        )
        return await self._send("republish_listing", actor, correlation_id, prepare)

    async def restrict_listing(
        self, actor: Actor, request: dto.Restrict, *, correlation_id: Text = None
    ) -> Availability:
        prepare = partial(_restriction, "restrict", Op.RESTRICT, request)
        return await self._send("restrict_listing", actor, correlation_id, prepare)

    async def unrestrict_listing(
        self, actor: Actor, request: dto.Restrict, *, correlation_id: Text = None
    ) -> Availability:
        prepare = partial(_restriction, "unrestrict", Op.UNRESTRICT, request)
        return await self._send("unrestrict_listing", actor, correlation_id, prepare)
