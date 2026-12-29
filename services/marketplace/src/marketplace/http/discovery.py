"""Gateway-only authenticated HTTP endpoints for public search and listing detail."""

import json
from typing import Protocol

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.exceptions import HTTPException

from marketplace.discovery.application import detail
from marketplace.discovery.domain import criteria, results
from marketplace.http import discovery_schemas as ds
from marketplace.http.security import trusted_actor
from marketplace.identity.application.authorization import assert_claimed_actor
from marketplace.identity.domain.values import TrustedTelegramIdentity
from marketplace.listings.domain.values import ListingId, ListingValidationError

_ROUTE = "/api/v1/discovery/search"
_DETAIL_ROUTE = "/api/v1/discovery/listings/{listing_id}"
_MAX_BODY_BYTES = 8192


class PublicSearchExecutor(Protocol):
    async def execute(
        self,
        *,
        actor: TrustedTelegramIdentity,
        criteria: criteria.SearchCriteria,
        sort: results.SearchSort = results.SearchSort.NEWEST,
        limit: int = 5,
        offset: int = 0,
        claimed_telegram_user_id: int | None = None,
    ) -> results.SearchPage: ...


class PublicDetailExecutor(Protocol):
    async def execute(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: ListingId,
        claimed_telegram_user_id: int | None = None,
    ) -> detail.ListingDetail | None: ...


def _reject_constant(_value: str) -> object:
    raise ValueError("Non-finite JSON constant")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


async def _read_bounded_body(request: Request) -> bytes:
    lengths = request.headers.getlist("content-length")
    if len(lengths) > 1:
        raise criteria.SearchCriteriaValidationError("Duplicate Content-Length")
    if len(lengths) == 1:
        raw_len = lengths[0].strip()
        if (
            not raw_len.isascii()
            or not raw_len.isdigit()
            or len(raw_len) > 10
            or int(raw_len) > _MAX_BODY_BYTES
        ):
            raise criteria.SearchCriteriaValidationError("Invalid Content-Length")
    chunks = bytearray()
    async for chunk in request.stream():
        if len(chunks) + len(chunk) > _MAX_BODY_BYTES:
            raise criteria.SearchCriteriaValidationError("Request body too large")
        chunks.extend(chunk)
    return bytes(chunks)


def _parse_json_object(raw: bytes) -> dict[str, object]:
    if not raw:
        raise criteria.SearchCriteriaValidationError("Empty request body")
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except UnicodeDecodeError, ValueError, RecursionError:
        parsed = None
    if not isinstance(parsed, dict):
        raise criteria.SearchCriteriaValidationError("Expected JSON object")
    return parsed


def _validate_request(payload: dict[str, object]) -> ds.DiscoverySearchRequest:
    try:
        return ds.DiscoverySearchRequest.model_validate(payload)
    except ValidationError:
        pass
    raise RequestValidationError(
        [{"loc": ("body",), "msg": "Validation error", "type": "value_error"}]
    )


async def _require_empty_body(request: Request) -> None:
    lengths = request.headers.getlist("content-length")
    if len(lengths) > 1:
        raise ListingValidationError("Duplicate Content-Length")
    if len(lengths) == 1:
        raw_len = lengths[0].strip(" \t")
        if not raw_len or len(raw_len) > 10 or raw_len.strip("0"):
            raise ListingValidationError("Unexpected request body")
    async for chunk in request.stream():
        if chunk:
            raise ListingValidationError("Unexpected request body")


def _install_search_route(app: FastAPI, service: PublicSearchExecutor) -> None:
    @app.post(_ROUTE)
    async def search(request: Request) -> ds.DiscoverySearchResponse:
        if getattr(request.state, "caller", None) != "telegram_gateway":
            raise HTTPException(403)
        actor = trusted_actor(request.headers)
        if request.query_params:
            raise criteria.SearchCriteriaValidationError("Unexpected query parameters")
        cts = request.headers.getlist("content-type")
        if (
            len(cts) != 1
            or cts[0].split(";", 1)[0].strip().lower() != "application/json"
        ):
            raise criteria.SearchCriteriaValidationError("Expected application/json")
        body = _validate_request(_parse_json_object(await _read_bounded_body(request)))
        assert_claimed_actor(actor, body.claimed_telegram_user_id)
        page = await service.execute(
            actor=actor,
            criteria=body.to_criteria(),
            sort=results.SearchSort(body.sort),
            limit=body.limit,
            offset=body.offset,
            claimed_telegram_user_id=body.claimed_telegram_user_id,
        )
        return ds.DiscoverySearchResponse.from_page(
            page, limit=body.limit, offset=body.offset
        )


def _install_detail_route(app: FastAPI, detail_service: PublicDetailExecutor) -> None:
    @app.get(_DETAIL_ROUTE)
    async def get_detail(
        listing_id: str, request: Request
    ) -> ds.DiscoveryDetailResponse:
        if getattr(request.state, "caller", None) != "telegram_gateway":
            raise HTTPException(403)
        actor = trusted_actor(request.headers)
        if request.query_params or request.scope.get("query_string"):
            raise ListingValidationError("Unexpected query parameters")
        await _require_empty_body(request)
        parsed_id = ds.parse_listing_id(listing_id)
        item = await detail_service.execute(actor=actor, listing_id=parsed_id)
        if item is None:
            raise detail.DetailNotFoundError("Listing not found")
        return ds.DiscoveryDetailResponse.from_detail(item)


def install_discovery_routes(
    app: FastAPI,
    service: PublicSearchExecutor | None,
    *,
    detail_service: PublicDetailExecutor | None = None,
) -> None:
    if service is not None:
        _install_search_route(app, service)
    if detail_service is not None:
        _install_detail_route(app, detail_service)
