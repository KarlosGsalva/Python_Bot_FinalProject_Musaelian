"""Internal notification_service-scoped HTTP endpoint for delivery revalidation."""

import json
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.exceptions import HTTPException

from marketplace.http.notification_schemas import (
    NotificationRevalidationRequest,
    NotificationRevalidationResponse,
)
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.listings.application.revalidation import (
    ModerationNotificationRevalidationService,
)
from marketplace.listings.application.revalidation_ports import (
    RevalidationValidationError,
)

_ROUTE = "/api/v1/internal/notifications/revalidate"
_MAX_BODY_BYTES = 8192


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
        raise RevalidationValidationError("Duplicate Content-Length")
    if len(lengths) == 1:
        raw_len = lengths[0].strip()
        if not raw_len.isascii() or not raw_len.isdigit():
            raise RevalidationValidationError("Invalid Content-Length")
        if len(raw_len) > 10 or int(raw_len) > _MAX_BODY_BYTES:
            raise RevalidationValidationError("Request body too large")
    chunks = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(chunks) + len(chunk) > _MAX_BODY_BYTES:
            raise RevalidationValidationError("Request body too large")
        chunks.extend(chunk)
    return bytes(chunks)


def _parse_json_object(raw: bytes) -> dict[str, object]:
    if not raw:
        raise RevalidationValidationError("Empty request body")
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except UnicodeDecodeError, ValueError, RecursionError:
        raise RevalidationValidationError("Malformed JSON body") from None
    if not isinstance(parsed, dict):
        raise RevalidationValidationError("Expected JSON object")
    return parsed


@dataclass(slots=True)
class NotificationRevalidationEndpoints:
    service: ModerationNotificationRevalidationService

    async def revalidate(self, request: Request) -> NotificationRevalidationResponse:
        if getattr(request.state, "caller", None) != "notification_service":
            raise HTTPException(403)
        if request.query_params:
            raise RevalidationValidationError("Unexpected query parameters")
        content_types = request.headers.getlist("content-type")
        if (
            len(content_types) != 1
            or content_types[0].split(";", 1)[0].strip().lower() != "application/json"
        ):
            raise RevalidationValidationError("Expected application/json")
        payload = _parse_json_object(await _read_bounded_body(request))
        try:
            body = NotificationRevalidationRequest.model_validate(payload)
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from None
        decision = await self.service.revalidate(body.to_command())
        return NotificationRevalidationResponse.from_decision(decision)


def install_notification_routes(
    app: FastAPI,
    settings: MarketplaceHttpSettings,
    service: ModerationNotificationRevalidationService | None,
) -> None:
    if service is None:
        return
    if settings.notification_service_token is None:
        raise ValueError("MARKETPLACE_NOTIFICATION_SERVICE_TOKEN")
    endpoints = NotificationRevalidationEndpoints(service)
    app.post(_ROUTE)(endpoints.revalidate)
