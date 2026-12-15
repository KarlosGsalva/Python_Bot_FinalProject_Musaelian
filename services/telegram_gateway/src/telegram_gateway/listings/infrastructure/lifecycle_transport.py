"""Authenticated request and failure boundaries for the lifecycle HTTP adapter."""

from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import InvalidOperation
from typing import Never

import httpx

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.infrastructure.parsing import safe_correlation
from telegram_gateway.listings.infrastructure import moderation_parsing as wire
from telegram_gateway.listings.lifecycle_validation import is_valid_actor
from telegram_gateway.logging import (
    bind_correlation_id,
    log_client_error,
    new_correlation_id,
    reset_correlation_id,
)


@dataclass(frozen=True, slots=True)
class LifecycleRequest[T]:
    method: str
    path: str
    decode: Callable[[object], T]
    params: dict[str, str] | None = None
    payload: dict[str, object] | None = field(default=None, repr=False)


async def discard_redirect_target(response: httpx.Response) -> None:
    # HTTPX prepares the next request even when redirects are disabled.
    if response.is_redirect:
        response.headers.pop("location", None)


def _fail(operation: str, code: Code, trace: str, failure: str | None = None) -> Never:
    token = bind_correlation_id(trace)
    try:
        log_client_error(
            operation=operation, error_code=code.value, failure_type=failure
        )
    finally:
        reset_correlation_id(token)
    error = GatewayContractError(code, trace)
    try:
        raise error from None
    finally:
        # The caller may already be handling an unrelated exception.
        error.__context__ = None


def _parse_response[T](
    response: httpx.Response, request: LifecycleRequest[T], trace: str, operation: str
) -> T:
    header = safe_correlation(response.headers.get("X-Correlation-Id"))
    media_type = response.headers.get("Content-Type", "").partition(";")[0]
    code, error_trace = Code.INVALID_RESPONSE, header or trace
    if media_type.strip().lower() != "application/json":
        _fail(operation, code, error_trace)
    try:
        body = wire.decode_json(response.content)
        if response.status_code == 200:
            return request.decode(body)
        if header is not None:
            code, error_trace = wire.parse_moderation_error(
                body, status=response.status_code, header=header, trace=trace
            )
    except ValueError, TypeError, AttributeError, InvalidOperation, RecursionError:
        pass
    _fail(operation, code, error_trace)


async def send_lifecycle_request[T](
    client: httpx.AsyncClient,
    operation: str,
    actor: Actor,
    correlation_id: str | None,
    prepare: Callable[[], LifecycleRequest[T]],
) -> T:
    trace = safe_correlation(correlation_id) or new_correlation_id()
    if not is_valid_actor(actor):
        _fail(operation, Code.ACTOR_MISMATCH, trace)
    headers = {"X-Correlation-Id": trace}
    headers["X-Actor-Telegram-User-Id"] = str(actor.telegram_user_id)
    if actor.telegram_username is not None:
        headers["X-Actor-Telegram-Username"] = actor.telegram_username
    try:
        try:
            request = prepare()
            outgoing = client.build_request(
                request.method,
                request.path,
                params=request.params,
                json=request.payload,
                headers=headers,
            )
        except ValueError, TypeError, AttributeError, InvalidOperation:
            _fail(operation, Code.VALIDATION_ERROR, trace)
        response = await client.send(outgoing)
    except (httpx.HTTPError, httpx.InvalidURL) as error:
        _fail(operation, Code.UNAVAILABLE, trace, type(error).__name__)
    return _parse_response(response, request, trace, operation)
