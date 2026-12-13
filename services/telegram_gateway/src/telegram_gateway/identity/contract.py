"""Gateway side of the /api/v1/identity entry and registration contract."""

import re
from dataclasses import dataclass
from enum import Enum
from typing import Protocol
from unicodedata import category
from uuid import UUID


@dataclass(frozen=True, slots=True)
class GatewayTelegramActor:
    """Identity supplied by trusted Telegram context."""

    telegram_user_id: int
    telegram_username: str | None = None

    def __post_init__(self) -> None:
        user_id = self.telegram_user_id
        if type(user_id) is not int or not 0 < user_id < 2**63:
            raise ValueError("Expected a positive signed 64-bit Telegram user ID")

        username = self.telegram_username
        if username is None:
            return
        if not isinstance(username, str):
            raise ValueError("Expected a Telegram username string")
        username = username.strip()
        if username:
            username = username.removeprefix("@")
            if not re.fullmatch(r"[A-Za-z0-9_]+", username):
                raise ValueError("Invalid Telegram username")
        object.__setattr__(self, "telegram_username", username or None)


class GatewayRegistrationState(Enum):
    UNREGISTERED = "UNREGISTERED"
    REGISTERED_REQUIRES_LEGAL_RECORDS = "REGISTERED_REQUIRES_LEGAL_RECORDS"
    REGISTERED_CURRENT = "REGISTERED_CURRENT"


class GatewayAdminPermission(Enum):
    MODERATE_LISTINGS = "MODERATE_LISTINGS"
    MODERATE_REVIEWS = "MODERATE_REVIEWS"
    RESOLVE_DISPUTES = "RESOLVE_DISPUTES"
    HANDLE_SAFETY_REPORTS = "HANDLE_SAFETY_REPORTS"
    ACCESS_PRIVATE_BOT_FEEDBACK = "ACCESS_PRIVATE_BOT_FEEDBACK"
    PERFORM_DISPUTE_FALLBACK = "PERFORM_DISPUTE_FALLBACK"
    MANAGE_MODERATORS = "MANAGE_MODERATORS"


@dataclass(frozen=True, slots=True)
class GatewayUserSummary:
    user_id: UUID
    display_name: str
    telegram_username: str | None = None
    is_super_moderator: bool = False
    permissions: frozenset[GatewayAdminPermission] = frozenset()


@dataclass(frozen=True, slots=True)
class GatewayEntryResponse:
    state: GatewayRegistrationState
    user: GatewayUserSummary | None


def _policy_version(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a non-blank policy version")
    return value.strip()


@dataclass(frozen=True, slots=True)
class GatewayRegistrationRequest:
    display_name: str
    accepted_terms_version: str
    acknowledged_privacy_notice_version: str

    def __post_init__(self) -> None:
        name = self.display_name
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
            raise ValueError("Display name must contain 1 to 100 characters")
        if any(category(char) in {"Cc", "Zl", "Zp"} for char in name):
            raise ValueError("Display name contains a control character or line break")
        object.__setattr__(self, "display_name", name.strip())

        terms = _policy_version(self.accepted_terms_version)
        privacy = _policy_version(self.acknowledged_privacy_notice_version)
        object.__setattr__(self, "accepted_terms_version", terms)
        object.__setattr__(self, "acknowledged_privacy_notice_version", privacy)


class GatewayContractErrorCode(Enum):
    VALIDATION_ERROR = "VALIDATION_ERROR"
    UNAUTHORIZED_SERVICE = "UNAUTHORIZED_SERVICE"
    ACTOR_MISMATCH = "ACTOR_MISMATCH"
    LEGAL_RECORDS_REQUIRED = "LEGAL_RECORDS_REQUIRED"
    FORBIDDEN = "FORBIDDEN"
    UNREGISTERED = "UNREGISTERED"
    NOT_FOUND = "NOT_FOUND"
    DUPLICATE_REGISTRATION = "DUPLICATE_REGISTRATION"
    CONFLICT = "CONFLICT"
    RATE_LIMITED = "RATE_LIMITED"
    UNAVAILABLE = "UNAVAILABLE"
    INVALID_RESPONSE = "INVALID_RESPONSE"


class GatewayContractError(RuntimeError):
    def __init__(
        self, code: GatewayContractErrorCode, correlation_id: str | None = None
    ) -> None:
        super().__init__(code.value)
        self.code = code
        self.correlation_id = correlation_id


class IdentityGatewayPort(Protocol):
    """Raise GatewayContractError for failed identity operations."""

    async def enter(
        self, actor: GatewayTelegramActor, *, correlation_id: str | None = None
    ) -> GatewayEntryResponse: ...

    async def register(
        self,
        actor: GatewayTelegramActor,
        request: GatewayRegistrationRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayUserSummary: ...
