"""Authenticated profile and consent requests to Marketplace Identity v1."""

from dataclasses import asdict, replace
from types import TracebackType
from typing import Self

import httpx

from telegram_gateway.identity import profile_contract as profile
from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.infrastructure import parsing
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.logging import log_client_error, new_correlation_id

Edit = profile.GatewayProfileUpdateRequest
Legal = profile.GatewayLegalRecordsUpdateRequest
Disclosure = profile.GatewayDisclosureRequest
type Change = Edit | Legal | Disclosure

_ROUTES = {
    "get_profile": ("GET", "", type(None)),
    "update_profile": ("PATCH", "/profile", Edit),
    "update_legal_records": ("PUT", "/legal-records", Legal),
    "record_direct_contact_disclosure": (
        "POST",
        "/direct-contact-disclosure",
        Disclosure,
    ),
}


def _valid(value: Actor | Change | None, expected: type[Actor | Change | None]) -> bool:
    if type(value) is not expected:
        return False
    try:
        return value is None or replace(value) == value
    except ValueError, AttributeError:
        return False


def _headers(actor: Actor, trace: str) -> dict[str, str]:
    if not _valid(actor, Actor):
        raise GatewayContractError(Code.ACTOR_MISMATCH, trace)
    headers = {
        "X-Actor-Telegram-User-Id": str(actor.telegram_user_id),
        "X-Correlation-Id": trace,
    }
    if actor.telegram_username is not None:
        headers["X-Actor-Telegram-Username"] = actor.telegram_username
    return headers


def _payload(request: Change | None) -> dict[str, str | None] | None:
    if request is None:
        return None
    if isinstance(request, Disclosure):
        return {"action": request.action.value, "version": request.version}
    return {k: v for k, v in asdict(request).items() if v is not profile.GATEWAY_UNSET}


async def _discard_redirect_target(response: httpx.Response) -> None:
    # HTTPX builds next_request even when redirects are disabled.
    if response.is_redirect:
        response.headers.pop("location", None)


class HttpProfileGatewayClient(profile.ProfileGatewayPort):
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

    async def get_profile(
        self, actor: Actor, *, correlation_id: str | None = None
    ) -> profile.GatewayProfile:
        return await self._send("get_profile", actor, None, correlation_id)

    async def update_profile(
        self, actor: Actor, request: Edit, *, correlation_id: str | None = None
    ) -> profile.GatewayProfile:
        return await self._send("update_profile", actor, request, correlation_id)

    async def update_legal_records(
        self, actor: Actor, request: Legal, *, correlation_id: str | None = None
    ) -> profile.GatewayProfile:
        return await self._send("update_legal_records", actor, request, correlation_id)

    async def record_direct_contact_disclosure(
        self, actor: Actor, request: Disclosure, *, correlation_id: str | None = None
    ) -> profile.GatewayProfile:
        return await self._send(
            "record_direct_contact_disclosure", actor, request, correlation_id
        )

    async def _send(
        self,
        operation: str,
        actor: Actor,
        request: Change | None,
        correlation_id: str | None,
    ) -> profile.GatewayProfile:
        method, suffix, expected = _ROUTES[operation]
        trace = parsing.safe_correlation(correlation_id) or new_correlation_id()
        headers = _headers(actor, trace)
        if not _valid(request, expected):
            raise GatewayContractError(Code.VALIDATION_ERROR, trace)
        path = f"/api/v1/identity/me{suffix}"
        try:
            response = await self._client.request(
                method, path, headers=headers, json=_payload(request)
            )
            return parsing.parse_response(response, 200, parsing.parse_profile, trace)
        except GatewayContractError as error:
            log_client_error(operation=operation, error_code=error.code.value)
            raise
        except httpx.HTTPError as error:
            code, failure = Code.UNAVAILABLE, type(error).__name__
        except UnicodeEncodeError as error:
            code, failure = Code.VALIDATION_ERROR, type(error).__name__
        log_client_error(
            operation=operation, error_code=code.value, failure_type=failure
        )
        raise GatewayContractError(code, trace)
