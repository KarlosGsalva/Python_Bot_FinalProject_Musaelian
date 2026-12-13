"""Gateway contract for authenticated /api/v1/identity/moderators operations."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol
from uuid import UUID

from telegram_gateway.identity.contract import (
    GatewayAdminPermission as Permission,
)
from telegram_gateway.identity.contract import GatewayTelegramActor as Actor
from telegram_gateway.identity.profile_contract import normalize_single_line

DELEGABLE_GATEWAY_PERMISSIONS = frozenset(
    {
        Permission.MODERATE_LISTINGS,
        Permission.MODERATE_REVIEWS,
        Permission.RESOLVE_DISPUTES,
        Permission.HANDLE_SAFETY_REPORTS,
        Permission.ACCESS_PRIVATE_BOT_FEEDBACK,
    }
)


class GatewayModeratorAction(Enum):
    GRANT = "GRANT"
    REVOKE = "REVOKE"


class GatewayModeratorRole(Enum):
    NONE = "NONE"
    MODERATOR = "MODERATOR"
    SUPER_MODERATOR = "SUPER_MODERATOR"


def parse_target_user_id(raw: str) -> UUID:
    normalized = normalize_single_line(raw)
    parsed = UUID(normalized)
    if normalized.lower() not in (str(parsed), parsed.hex):
        raise ValueError("Invalid target user ID")
    return parsed


@dataclass(frozen=True, slots=True)
class GatewayModeratorChangeRequest:
    target_user_id: UUID
    action: GatewayModeratorAction
    permissions: frozenset[Permission]
    reason: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.target_user_id, UUID):
            raise ValueError("Expected a validated target user ID")
        if not isinstance(self.action, GatewayModeratorAction):
            raise ValueError("Expected a valid moderator action")
        if (
            type(self.permissions) is not frozenset
            or not self.permissions
            or not all(isinstance(p, Permission) for p in self.permissions)
        ):
            raise ValueError("Expected a non-empty immutable permission set")
        if (
            self.action is GatewayModeratorAction.GRANT
            and not self.permissions <= DELEGABLE_GATEWAY_PERMISSIONS
        ):
            raise ValueError("Only ordinary moderator permissions are delegable")
        reason = normalize_single_line(self.reason)
        if len(reason) > 500:
            raise ValueError("Audit reason exceeds 500 characters")
        object.__setattr__(self, "reason", reason)


@dataclass(frozen=True, slots=True)
class GatewayModeratorAccessResult:
    target_user_id: UUID
    role: GatewayModeratorRole
    is_super_moderator: bool
    permissions: frozenset[Permission]
    changed: bool
    changed_permissions: frozenset[Permission]


class ModeratorAdminGatewayPort(Protocol):
    """Raise GatewayContractError for failed moderator administration calls."""

    async def grant_permissions(
        self,
        actor: Actor,
        request: GatewayModeratorChangeRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayModeratorAccessResult: ...

    async def revoke_permissions(
        self,
        actor: Actor,
        request: GatewayModeratorChangeRequest,
        *,
        correlation_id: str | None = None,
    ) -> GatewayModeratorAccessResult: ...
