"""Authenticated Marketplace city catalog and listing draft requests."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from types import TracebackType
from typing import Self
from uuid import UUID

import httpx

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.infrastructure import parsing
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings.infrastructure import draft_parsing as wire
from telegram_gateway.logging import (
    bind_correlation_id,
    log_client_error,
    new_correlation_id,
    reset_correlation_id,
)

_DRAFTS = "/api/v1/listings/drafts"
_ROUTES = {
    "list_cities": ("GET", "/api/v1/discovery/cities", 200),
    "create_draft": ("POST", _DRAFTS, 201),
    "list_own_drafts": ("GET", _DRAFTS, 200),
    "get_own_draft": ("GET", _DRAFTS, 200),
    "edit_draft": ("PATCH", _DRAFTS, 200),
}


def _headers(actor: Actor, trace: str) -> dict[str, str]:
    try:
        if type(actor) is not Actor or replace(actor) != actor:
            raise ValueError
    except ValueError, AttributeError:
        raise GatewayContractError(Code.ACTOR_MISMATCH, trace) from None
    headers = {
        "X-Actor-Telegram-User-Id": str(actor.telegram_user_id),
        "X-Correlation-Id": trace,
    }
    if actor.telegram_username is not None:
        headers["X-Actor-Telegram-Username"] = actor.telegram_username
    return headers


@contextmanager
def _client_errors(operation: str, trace: str) -> Generator[None]:
    try:
        yield
        return
    except GatewayContractError as error:
        code, trace, failure_type = error.code, error.correlation_id or trace, None
    except httpx.HTTPError as error:
        code, failure_type = Code.UNAVAILABLE, type(error).__name__
    except ValueError as error:
        code, failure_type = Code.VALIDATION_ERROR, type(error).__name__
    token = bind_correlation_id(trace)
    try:
        log_client_error(
            operation=operation, error_code=code.value, failure_type=failure_type
        )
    finally:
        reset_correlation_id(token)
    raise GatewayContractError(code, trace) from None


async def _discard_redirect_target(response: httpx.Response) -> None:
    # HTTPX builds next_request even when redirects are disabled.
    if response.is_redirect:
        response.headers.pop("location", None)


class HttpListingDraftGatewayClient(draft.ListingDraftGatewayPort):
    def __init__(
        self,
        settings: MarketplaceClientSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=settings.timeout_seconds,
            follow_redirects=False,
            event_hooks={"response": [_discard_redirect_target]},
            transport=transport,
            headers={
                "Authorization": f"Bearer {settings.service_token}",
                "Accept": "application/json",
            },
        )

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

    async def list_cities(
        self,
        actor: Actor,
        *,
        country_code: draft.Text = None,
        query: draft.Text = None,
        correlation_id: draft.Text = None,
    ) -> tuple[draft.City, ...]:
        return await self._send(
            "list_cities",
            actor,
            wire.parse_city_catalog,
            correlation_id,
            params={"country_code": country_code, "query": query},
        )

    async def create_draft(
        self, actor: Actor, request: draft.Create, *, correlation_id: draft.Text = None
    ) -> draft.Draft:
        return await self._send(
            "create_draft", actor, wire.parse_draft, correlation_id, change=request
        )

    async def list_own_drafts(
        self, actor: Actor, *, correlation_id: draft.Text = None
    ) -> tuple[draft.Draft, ...]:
        return await self._send(
            "list_own_drafts", actor, wire.parse_draft_list, correlation_id
        )

    async def get_own_draft(
        self, actor: Actor, listing_id: UUID, *, correlation_id: draft.Text = None
    ) -> draft.Draft:
        return await self._send(
            "get_own_draft",
            actor,
            wire.parse_draft,
            correlation_id,
            listing_id=listing_id,
        )

    async def edit_draft(
        self,
        actor: Actor,
        listing_id: UUID,
        request: draft.Edit,
        *,
        correlation_id: draft.Text = None,
    ) -> draft.Draft:
        return await self._send(
            "edit_draft",
            actor,
            wire.parse_draft,
            correlation_id,
            listing_id=listing_id,
            change=request,
        )

    async def _send[T](
        self,
        operation: str,
        actor: Actor,
        decode: Callable[[object], T],
        correlation_id: draft.Text,
        *,
        listing_id: UUID | None = None,
        change: draft.Create | draft.Edit | None = None,
        params: dict[str, str | None] | None = None,
    ) -> T:
        method, path, expected = _ROUTES[operation]
        trace = parsing.safe_correlation(correlation_id) or new_correlation_id()
        with _client_errors(operation, trace):
            headers = _headers(actor, trace)
            filters = {k: v for k, v in (params or {}).items() if v is not None}
            if any(not isinstance(value, str) for value in filters.values()):
                raise ValueError
            if operation in {"get_own_draft", "edit_draft"}:
                if type(listing_id) is not UUID:
                    raise ValueError
                path = f"{path}/{listing_id}"
            response = await self._client.request(
                method,
                path,
                headers=headers,
                params=filters,
                json=wire.draft_payload(method, change),
            )
            return parsing.parse_response(response, expected, decode, trace)
