"""Authenticated moderator administration requests to Marketplace Identity v1."""

from dataclasses import replace
from types import TracebackType
from typing import Self
from uuid import UUID

import httpx

from telegram_gateway.identity.contract import GatewayAdminPermission as Permission
from telegram_gateway.identity.contract import GatewayContractError
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.infrastructure import parsing
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
from telegram_gateway.identity.moderator_contract import (
    GatewayModeratorAccessResult,
    GatewayModeratorAction,
    GatewayModeratorChangeRequest,
    GatewayModeratorRole,
    ModeratorAdminGatewayPort,
)
from telegram_gateway.logging import log_client_error, new_correlation_id

_ROUTES = {
    GatewayModeratorAction.GRANT: ("grant_permissions", "grants"),
    GatewayModeratorAction.REVOKE: ("revoke_permissions", "revocations"),
}


def _parse_permissions(values: list[object]) -> frozenset[Permission]:
    if not all(isinstance(value, str) for value in values):
        raise ValueError
    permissions = frozenset(Permission(value) for value in values)
    if len(permissions) != len(values):
        raise ValueError
    return permissions


def parse_moderator_result(body: object) -> GatewayModeratorAccessResult:
    match body:
        case {
            "target_user_id": str(raw_target),
            "role": str(raw_role),
            "is_super_moderator": bool(is_super_moderator),
            "permissions": list(permissions),
            "changed": bool(changed),
            "changed_permissions": list(changed_permissions),
        } if len(body) == 6:
            target = UUID(raw_target)
            if raw_target not in (str(target), target.hex):
                raise ValueError
            affected = _parse_permissions(changed_permissions)
            if changed != bool(affected):
                raise ValueError
            return GatewayModeratorAccessResult(
                target,
                GatewayModeratorRole(raw_role),
                is_super_moderator,
                _parse_permissions(permissions),
                changed,
                affected,
            )
    raise ValueError


def _valid[T: (Actor, GatewayModeratorChangeRequest)](
    value: T, expected: type[T]
) -> bool:
    if type(value) is not expected:
        return False
    try:
        return replace(value) == value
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


def _payload(
    request: GatewayModeratorChangeRequest, action: GatewayModeratorAction, trace: str
) -> dict[str, str | list[str]]:
    if (
        not _valid(request, GatewayModeratorChangeRequest)
        or request.action is not action
    ):
        raise GatewayContractError(Code.VALIDATION_ERROR, trace)
    return {
        "permissions": sorted(permission.value for permission in request.permissions),
        "reason": request.reason,
    }


async def _discard_redirect_target(response: httpx.Response) -> None:
    # HTTPX builds next_request even when redirects are disabled.
    if response.is_redirect:
        response.headers.pop("location", None)


class HttpModeratorAdminGatewayClient(ModeratorAdminGatewayPort):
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

    async def grant_permissions(
        self,
        actor: Actor,
        request: GatewayModeratorChangeRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayModeratorAccessResult:
        return await self._send(
            GatewayModeratorAction.GRANT, actor, request, correlation_id
        )

    async def revoke_permissions(
        self,
        actor: Actor,
        request: GatewayModeratorChangeRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayModeratorAccessResult:
        return await self._send(
            GatewayModeratorAction.REVOKE, actor, request, correlation_id
        )

    async def _send(
        self,
        action: GatewayModeratorAction,
        actor: Actor,
        request: GatewayModeratorChangeRequest,
        correlation_id: str | None,
    ) -> GatewayModeratorAccessResult:
        operation, suffix = _ROUTES[action]
        trace = parsing.safe_correlation(correlation_id) or new_correlation_id()
        try:
            headers = _headers(actor, trace)
            payload = _payload(request, action, trace)
            path = f"/api/v1/identity/moderators/{request.target_user_id}/{suffix}"
            response = await self._client.post(path, headers=headers, json=payload)
            return parsing.parse_response(response, 200, parse_moderator_result, trace)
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
