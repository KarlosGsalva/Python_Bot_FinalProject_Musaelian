"""Authenticated Gateway HTTP adapter for Marketplace Discovery search and detail."""

import asyncio
from collections.abc import Callable
from decimal import InvalidOperation
from types import TracebackType
from typing import Never, Self
from uuid import UUID

import httpx

from telegram_gateway import logging as gw_log
from telegram_gateway.discovery.application.deep_link import PublicListingDetailPort
from telegram_gateway.discovery.application.search import SearchPort
from telegram_gateway.discovery.domain import criteria, detail, results
from telegram_gateway.discovery.infrastructure import parsing as wire
from telegram_gateway.identity import contract
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.infrastructure.parsing import safe_correlation
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.listings.lifecycle_contract import is_canonical_uuid
from telegram_gateway.listings.lifecycle_validation import is_valid_actor

Actor = contract.GatewayTelegramActor
_SEARCH_OP, _DETAIL_OP = "search_listings", "get_public_listing_detail"
_PREPARE_ERRS = (AttributeError, TypeError, ValueError, OverflowError, InvalidOperation)
_PARSE_ERRS = (
    UnicodeDecodeError,
    ValueError,
    TypeError,
    InvalidOperation,
    RecursionError,
)


async def _discard_redirect_target(response: httpx.Response) -> None:
    if response.is_redirect:
        response.headers.pop("location", None)


def _resolve_trace(correlation_id: str | None) -> str:
    return (
        safe_correlation(correlation_id)
        or safe_correlation(gw_log.active_correlation_id())
        or gw_log.new_correlation_id()
    )


def _fail(op: str, code: Code, trace: str, failure: str | None = None) -> Never:
    token = gw_log.bind_correlation_id(trace)
    try:
        gw_log.log_client_error(
            operation=op, error_code=code.value, failure_type=failure
        )
    finally:
        gw_log.reset_correlation_id(token)
    error = contract.GatewayContractError(code, trace)
    try:
        raise error from None
    finally:
        error.__context__ = None


def _require_actor(op: str, actor: object, trace: str) -> Actor:
    if type(actor) is not Actor:
        _fail(op, Code.ACTOR_MISMATCH, trace)
    uid = getattr(actor, "telegram_user_id", None)
    name = getattr(actor, "telegram_username", False)
    if type(uid) is not int or (name is not None and type(name) is not str):
        _fail(op, Code.ACTOR_MISMATCH, trace)
    if not is_valid_actor(actor):
        _fail(op, Code.ACTOR_MISMATCH, trace)
    return actor


def _prepare_search(
    actor: Actor, draft: criteria.SearchDraft, offset: int, trace: str
) -> tuple[criteria.SearchDraft, bytes]:
    if type(draft) is not criteria.SearchDraft:
        _fail(_SEARCH_OP, Code.ACTOR_MISMATCH, trace)
    uid = getattr(draft, "telegram_user_id", None)
    if type(uid) is not int or uid != actor.telegram_user_id:
        _fail(_SEARCH_OP, Code.ACTOR_MISMATCH, trace)
    try:
        if draft.correction_hint() is not None:
            raise ValueError("Invalid search criteria")
        if type(offset) is not int or not 0 <= offset < results.MAX_WINDOW:
            raise ValueError("Invalid search offset")
        return wire.encode_search_request(draft, offset)
    except _PREPARE_ERRS:
        _fail(_SEARCH_OP, Code.VALIDATION_ERROR, trace)


async def _read_bounded_body(response: httpx.Response) -> bytes | None:
    if response.is_redirect or not wire.has_valid_stream_headers(response.headers):
        return None
    buf = bytearray()
    async for chunk in response.aiter_raw():
        if len(buf) + len(chunk) > wire.MAX_RESPONSE_BYTES:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _request_headers(actor: Actor, trace: str, content: bytes | None) -> dict[str, str]:
    headers = {
        "X-Actor-Telegram-User-Id": str(actor.telegram_user_id),
        "X-Correlation-Id": trace,
    }
    if actor.telegram_username is not None:
        headers["X-Actor-Telegram-Username"] = actor.telegram_username
    if content is not None:
        headers["Content-Type"] = "application/json"
    return headers


type _RawResponse = tuple[int, httpx.Headers, bytes]


def _handle_response[T](
    op: str,
    resp: _RawResponse,
    trace: str,
    decode: Callable[[bytes], T],
    *,
    allow_not_found: bool = False,
) -> T | None:
    status, headers, raw = resp
    if status == 200:
        if not wire.is_valid_json_success(headers, trace):
            _fail(op, Code.INVALID_RESPONSE, trace)
        try:
            return decode(raw)
        except _PARSE_ERRS:
            _fail(op, Code.INVALID_RESPONSE, trace)
    code = wire.parse_error_outcome(
        status, headers, raw, trace=trace, allow_not_found=allow_not_found
    )
    if code is None:
        return None
    _fail(op, code, trace)


class HttpDiscoveryGatewayClient(SearchPort, PublicListingDetailPort):
    """Stateless authenticated HTTP adapter for Discovery v1 search and detail."""

    def __init__(
        self,
        settings: MarketplaceClientSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        resolved = (
            httpx.AsyncHTTPTransport(retries=0) if transport is None else transport
        )
        self._client = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=settings.timeout_seconds,
            follow_redirects=False,
            event_hooks={"response": [_discard_redirect_target]},
            transport=resolved,
            headers={
                "Authorization": f"Bearer {settings.service_token}",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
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

    async def search(
        self,
        actor: Actor,
        draft: criteria.SearchDraft,
        offset: int,
        *,
        correlation_id: str | None = None,
    ) -> results.SearchPage:
        trace = _resolve_trace(correlation_id)
        verified = _require_actor(_SEARCH_OP, actor, trace)
        norm, raw_req = _prepare_search(verified, draft, offset, trace)
        resp = await self._send(
            _SEARCH_OP, "POST", "/api/v1/discovery/search", verified, trace, raw_req
        )
        page = _handle_response(
            _SEARCH_OP, resp, trace, lambda b: wire.parse_search_page(b, norm, offset)
        )
        if page is None:
            _fail(_SEARCH_OP, Code.INVALID_RESPONSE, trace)
        return page

    async def get_public_listing_detail(
        self, actor: Actor, listing_id: UUID, *, correlation_id: str | None = None
    ) -> detail.PublicListingDetail | None:
        trace = _resolve_trace(correlation_id)
        verified = _require_actor(_DETAIL_OP, actor, trace)
        try:
            if not is_canonical_uuid(listing_id):
                raise ValueError
        except AttributeError, TypeError, ValueError:
            _fail(_DETAIL_OP, Code.VALIDATION_ERROR, trace)
        path = f"/api/v1/discovery/listings/{listing_id}"
        resp = await self._send(_DETAIL_OP, "GET", path, verified, trace)
        return _handle_response(
            _DETAIL_OP,
            resp,
            trace,
            lambda b: wire.parse_public_detail(b, listing_id),
            allow_not_found=True,
        )

    async def _send(
        self,
        op: str,
        method: str,
        path: str,
        actor: Actor,
        trace: str,
        content: bytes | None = None,
    ) -> _RawResponse:
        headers = _request_headers(actor, trace, content)
        invalid, failure = False, None
        cancelled: asyncio.CancelledError | None = None
        status, resp_headers, raw = 0, httpx.Headers(), b""
        try:
            async with self._client.stream(
                method, path, headers=headers, content=content
            ) as response:
                status, resp_headers = response.status_code, response.headers
                try:
                    body = await _read_bounded_body(response)
                except asyncio.CancelledError as exc:
                    cancelled = exc
                    raise
                except (httpx.HTTPError, httpx.InvalidURL) as exc:
                    failure = type(exc).__name__
                else:
                    invalid, raw = (body is None), (body or b"")
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            if cancelled is None and not invalid and failure is None:
                failure = type(exc).__name__
        if cancelled is not None:
            raise cancelled
        if invalid:
            _fail(op, Code.INVALID_RESPONSE, trace)
        if failure is not None:
            _fail(op, Code.UNAVAILABLE, trace, failure)
        return status, resp_headers, raw
