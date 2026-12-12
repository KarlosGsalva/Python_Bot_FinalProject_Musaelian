"""Authenticated entry and registration over the Marketplace Identity v1 API."""

from dataclasses import asdict, replace
from types import TracebackType
from typing import Self
from uuid import uuid4

import httpx

from telegram_gateway.identity import contract
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.infrastructure import parsing
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.logging import log_client_error

type _Input = contract.GatewayTelegramActor | contract.GatewayRegistrationRequest


def _valid(value: _Input, expected: type[_Input]) -> bool:
    """Re-run the frozen DTO's validation and check that it is already normalized."""
    if type(value) is not expected:
        return False
    try:
        return replace(value) == value
    except ValueError:
        return False


async def _discard_redirect_target(response: httpx.Response) -> None:
    # HTTPX otherwise parses Location to build next_request even with redirects off.
    if response.is_redirect:
        response.headers.pop("location", None)


class HttpIdentityGatewayClient(contract.IdentityGatewayPort):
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

    async def enter(
        self, actor: contract.GatewayTelegramActor, *, correlation_id: str | None = None
    ) -> contract.GatewayEntryResponse:
        trace = parsing.safe_correlation(correlation_id) or str(uuid4())
        response = await self._post("enter", actor, {}, trace)
        try:
            return parsing.parse_response(response, 200, parsing.parse_entry, trace)
        except contract.GatewayContractError as error:
            log_client_error(operation="enter", error_code=error.code.value)
            raise

    async def register(
        self,
        actor: contract.GatewayTelegramActor,
        request: contract.GatewayRegistrationRequest,
        *,
        correlation_id: str | None = None,
    ) -> contract.GatewayUserSummary:
        trace = parsing.safe_correlation(correlation_id) or str(uuid4())
        if not _valid(request, contract.GatewayRegistrationRequest):
            raise contract.GatewayContractError(Code.VALIDATION_ERROR, trace)
        response = await self._post("register", actor, asdict(request), trace)
        try:
            return parsing.parse_response(response, 201, parsing.parse_user, trace)
        except contract.GatewayContractError as error:
            log_client_error(operation="register", error_code=error.code.value)
            raise

    async def _post(
        self,
        operation: str,
        actor: contract.GatewayTelegramActor,
        body: dict[str, str],
        trace: str,
    ) -> httpx.Response:
        if not _valid(actor, contract.GatewayTelegramActor):
            raise contract.GatewayContractError(Code.ACTOR_MISMATCH, trace)
        headers = {
            "X-Actor-Telegram-User-Id": str(actor.telegram_user_id),
            "X-Correlation-Id": trace,
        }
        if actor.telegram_username is not None:
            headers["X-Actor-Telegram-Username"] = actor.telegram_username
        try:
            return await self._client.post(
                f"/api/v1/identity/{operation}", headers=headers, json=body
            )
        except httpx.HTTPError as exc:
            code = Code.UNAVAILABLE
            failure = type(exc).__name__
        except UnicodeEncodeError as exc:
            code = Code.VALIDATION_ERROR
            failure = type(exc).__name__
        log_client_error(
            operation=operation, error_code=code.value, failure_type=failure
        )
        raise contract.GatewayContractError(code, trace)
