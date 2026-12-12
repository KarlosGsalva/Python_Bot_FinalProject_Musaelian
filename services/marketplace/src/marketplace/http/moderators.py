"""Authenticated grants and revocations of ordinary moderator permissions."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel, ConfigDict

from marketplace.http.security import trusted_actor
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.grants import ModeratorGrantService
from marketplace.identity.domain.grants import PermissionChangeResult
from marketplace.identity.domain.permissions import AdminPermission
from marketplace.identity.domain.values import IdentityValidationError, UserId


class ModeratorPermissionChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    permissions: list[str]
    reason: str
    claimed_telegram_user_id: int | None = None

    def permission_set(self) -> frozenset[AdminPermission]:
        if not self.permissions or len(set(self.permissions)) != len(self.permissions):
            raise IdentityValidationError("Distinct permissions are required")
        try:
            return frozenset(AdminPermission[name] for name in self.permissions)
        except KeyError as exc:
            raise IdentityValidationError("Unknown permission") from exc


class ModeratorAccessResponse(BaseModel):
    target_user_id: str
    role: Literal["NONE", "MODERATOR", "SUPER_MODERATOR"]
    is_super_moderator: bool
    permissions: list[str]
    changed: bool
    changed_permissions: list[str]


def _target(value: str) -> UserId:
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise IdentityValidationError("Invalid target user ID") from exc
    if value.lower() not in (str(parsed), parsed.hex):
        raise IdentityValidationError("Invalid target user ID")
    return UserId(parsed)


def _response(result: PermissionChangeResult) -> ModeratorAccessResponse:
    access = result.access
    audit = result.audit_record
    return ModeratorAccessResponse(
        target_user_id=str(access.user_id.value),
        role=access.role.name,
        is_super_moderator=access.is_super_moderator,
        permissions=sorted(p.name for p in access.permissions),
        changed=audit is not None,
        changed_permissions=sorted(p.name for p in audit.permissions) if audit else [],
    )


@dataclass(slots=True)
class ModeratorEndpoints:
    settings: MarketplaceHttpSettings
    service: ModeratorGrantService

    async def grant(
        self,
        request: Request,
        target_user_id: str,
        body: ModeratorPermissionChangeRequest,
    ) -> ModeratorAccessResponse:
        result = await self.service.grant_permissions(
            actor=trusted_actor(request.headers),
            target_user_id=_target(target_user_id),
            permissions=body.permission_set(),
            reason=body.reason,
            required_versions=self.settings.required_legal_versions,
            claimed_telegram_user_id=body.claimed_telegram_user_id,
        )
        return _response(result)

    async def revoke(
        self,
        request: Request,
        target_user_id: str,
        body: ModeratorPermissionChangeRequest,
    ) -> ModeratorAccessResponse:
        result = await self.service.revoke_permissions(
            actor=trusted_actor(request.headers),
            target_user_id=_target(target_user_id),
            permissions=body.permission_set(),
            reason=body.reason,
            required_versions=self.settings.required_legal_versions,
            claimed_telegram_user_id=body.claimed_telegram_user_id,
        )
        return _response(result)
