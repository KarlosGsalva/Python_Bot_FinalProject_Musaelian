"""Decode the Identity v1 wire format without forwarding provider diagnostics."""

import re
from collections.abc import Callable
from unicodedata import category
from uuid import UUID

import httpx

from telegram_gateway.identity import contract
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.contract import GatewayRegistrationState as State

_STATUS_CODES = {
    400: Code.VALIDATION_ERROR,
    401: Code.UNAUTHORIZED_SERVICE,
    403: Code.FORBIDDEN,
    404: Code.UNREGISTERED,
    409: Code.CONFLICT,
    422: Code.VALIDATION_ERROR,
    429: Code.RATE_LIMITED,
}


def safe_correlation(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value):
        return value
    return None


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _body(response: httpx.Response) -> object:
    media_type = response.headers.get("Content-Type", "").partition(";")[0]
    if media_type.strip().lower() == "application/json":
        try:
            return response.json(object_pairs_hook=_unique_fields)
        except ValueError, RecursionError:
            return None
    return None


def _error_code(status: int, code: object) -> Code:
    if not 400 <= status < 600:
        return Code.INVALID_RESPONSE
    if isinstance(code, str) and code in Code and code != Code.INVALID_RESPONSE.value:
        return Code(code)
    if status >= 500:
        return Code.UNAVAILABLE
    return _STATUS_CODES.get(status, Code.INVALID_RESPONSE)


def parse_response[T](
    response: httpx.Response, expected: int, decode: Callable[[object], T], trace: str
) -> T:
    body = _body(response)
    header = safe_correlation(response.headers.get("X-Correlation-Id"))
    if response.status_code == expected:
        try:
            return decode(body)
        except ValueError:
            pass
        raise contract.GatewayContractError(Code.INVALID_RESPONSE, header or trace)

    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        error = {}
    raise contract.GatewayContractError(
        _error_code(response.status_code, error.get("code")),
        header or safe_correlation(error.get("correlation_id")) or trace,
    )


def parse_entry(body: object) -> contract.GatewayEntryResponse:
    match body:
        case {"state": str(value), "user": user} if len(body) == 2:
            state = State(value)
            if user is None and state is not State.REGISTERED_CURRENT:
                return contract.GatewayEntryResponse(state, None)
            return contract.GatewayEntryResponse(state, parse_user(user))
    raise ValueError


def parse_user(body: object) -> contract.GatewayUserSummary:
    match body:
        case {
            "user_id": str(user_id),
            "display_name": str(name),
            "telegram_username": (str() | None) as username,
            "is_super_moderator": bool(super_moderator),
            "permissions": list(values),
        } if len(body) == 5:
            identifier = UUID(user_id)
            if user_id.lower() not in (str(identifier), identifier.hex):
                raise ValueError
            if not name.strip() or len(name) > 100:
                raise ValueError
            if any(category(c) in {"Cc", "Zl", "Zp", "Cs"} for c in name):
                raise ValueError
            if username is not None and not re.fullmatch(r"[A-Za-z0-9_]+", username):
                raise ValueError
            permissions = frozenset(contract.GatewayAdminPermission(v) for v in values)
            if len(permissions) != len(values):
                raise ValueError
            return contract.GatewayUserSummary(
                identifier, name, username, super_moderator, permissions
            )
    raise ValueError
