"""Authenticated Marketplace moderation queue and decision requests."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import partial
from types import TracebackType
from typing import Self

import httpx

from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.infrastructure.parsing import safe_correlation
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.listings import moderation_contract as dto
from telegram_gateway.listings.infrastructure import moderation_parsing as wire
from telegram_gateway.logging import (
    bind_correlation_id,
    log_client_error,
    new_correlation_id,
    reset_correlation_id,
)

_BASE = "/api/v1/moderation/listings"
Approve = dto.GatewayApproveSubmissionRequest
Reject = dto.GatewayRejectSubmissionRequest
Outcome = dto.GatewayModerationOutcome


def _headers(actor: Actor, trace: str) -> dict[str, str]:
    try:
        valid = type(actor) is Actor and replace(actor) == actor
    except ValueError, AttributeError:
        valid = False
    if not valid:
        raise GatewayContractError(Code.ACTOR_MISMATCH, trace) from None
    headers = {
        "X-Actor-Telegram-User-Id": str(actor.telegram_user_id),
        "X-Correlation-Id": trace,
    }
    if actor.telegram_username is not None:
        headers["X-Actor-Telegram-Username"] = actor.telegram_username
    return headers


async def _call[T](
    operation: str,
    actor: Actor,
    correlation_id: str | None,
    send: Callable[[dict[str, str], str], Awaitable[T]],
) -> T:
    trace = safe_correlation(correlation_id) or new_correlation_id()
    try:
        return await send(_headers(actor, trace), trace)
    except GatewayContractError as error:
        code, trace, failure = error.code, error.correlation_id or trace, None
    except (httpx.HTTPError, httpx.InvalidURL) as error:
        code, failure = Code.UNAVAILABLE, type(error).__name__
    except ValueError, AttributeError:
        code, failure = Code.VALIDATION_ERROR, None
    token = bind_correlation_id(trace)
    try:
        log_client_error(
            operation=operation, error_code=code.value, failure_type=failure
        )
    finally:
        reset_correlation_id(token)
    raise GatewayContractError(code, trace) from None


async def _discard_redirect_target(response: httpx.Response) -> None:
    # HTTPX builds next_request even when redirects are disabled.
    if response.is_redirect:
        response.headers.pop("location", None)


def _parse_response[T](
    response: httpx.Response, decode: Callable[[object], T], trace: str
) -> T:
    header = safe_correlation(response.headers.get("X-Correlation-Id"))
    media_type = response.headers.get("Content-Type", "").partition(";")[0]
    code, error_trace = Code.INVALID_RESPONSE, header or trace
    try:
        if media_type.strip().lower() == "application/json":
            body = wire.decode_json(response.content)
            if response.status_code == 200:
                return decode(body)
            code, error_trace = wire.parse_moderation_error(
                body, status=response.status_code, header=header, trace=trace
            )
    except ValueError, RecursionError:
        pass
    raise GatewayContractError(code, error_trace) from None


class HttpListingModerationGatewayClient(dto.ListingModerationGatewayPort):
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
            transport=transport
            if transport is not None
            else httpx.AsyncHTTPTransport(retries=0),
            event_hooks={"response": [_discard_redirect_target]},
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

    async def list_queue(
        self, actor: Actor, *, correlation_id: str | None = None
    ) -> tuple[dto.GatewayModerationQueueEntry, ...]:
        async def send(
            headers: dict[str, str], trace: str
        ) -> tuple[dto.GatewayModerationQueueEntry, ...]:
            response = await self._client.get(f"{_BASE}/queue", headers=headers)
            return _parse_response(response, wire.parse_moderation_queue, trace)

        return await _call("list_moderation_queue", actor, correlation_id, send)

    async def approve_submission(
        self, actor: Actor, request: Approve, *, correlation_id: str | None = None
    ) -> dto.GatewayModerationDecisionResult:
        return await self._decide(
            actor, request, correlation_id, Outcome.APPROVED, wire.approve_payload
        )

    async def reject_submission(
        self, actor: Actor, request: Reject, *, correlation_id: str | None = None
    ) -> dto.GatewayModerationDecisionResult:
        return await self._decide(
            actor, request, correlation_id, Outcome.REJECTED, wire.reject_payload
        )

    async def _decide[T: (Approve, Reject)](
        self,
        actor: Actor,
        request: T,
        correlation_id: str | None,
        outcome: Outcome,
        serialize: Callable[[T], dict[str, object]],
    ) -> dto.GatewayModerationDecisionResult:
        action = "approve" if outcome is Outcome.APPROVED else "reject"

        async def send(
            headers: dict[str, str], trace: str
        ) -> dto.GatewayModerationDecisionResult:
            payload = serialize(request)
            submission_id = request.submission_id
            response = await self._client.post(
                f"{_BASE}/submissions/{submission_id}/{action}",
                headers=headers,
                json=payload,
            )
            decode = partial(
                wire.parse_decision_result,
                expected_submission_id=submission_id,
                expected_outcome=outcome,
            )
            return _parse_response(response, decode, trace)

        return await _call(f"{action}_submission", actor, correlation_id, send)
