"""Ordinary moderator permission changes and their attributable audit records."""

from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum, auto

from marketplace.identity.domain.legal import normalize_utc_timestamp
from marketplace.identity.domain.permissions import (
    DELEGABLE_MODERATOR_PERMISSIONS,
    AdministrativeAccess,
    AdminPermission,
    assert_not_protected_super_moderator_target,
    has_administrative_permission,
    validate_admin_permission,
)
from marketplace.identity.domain.values import (
    IdentityValidationError,
    UserId,
    has_control_characters,
)


class PermissionAuditAction(Enum):
    GRANT = auto()
    REVOKE = auto()


def normalize_audit_reason(reason: str) -> str:
    if not isinstance(reason, str) or has_control_characters(reason):
        raise IdentityValidationError("A single-line audit reason is required")
    reason = reason.strip()
    if not 1 <= len(reason) <= 500:
        raise IdentityValidationError("Audit reason must contain 1 to 500 characters")
    return reason


@dataclass(frozen=True, slots=True)
class PermissionAuditRecord:
    actor_user_id: UserId
    target_user_id: UserId
    action: PermissionAuditAction
    permissions: frozenset[AdminPermission]
    reason: str = field(repr=False)
    recorded_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.actor_user_id, UserId) or not isinstance(
            self.target_user_id, UserId
        ):
            raise IdentityValidationError("Validated actor and target IDs are required")
        if not isinstance(self.action, PermissionAuditAction):
            raise IdentityValidationError("Invalid permission audit action")
        if type(self.permissions) is not frozenset or not self.permissions:
            raise IdentityValidationError(
                "A non-empty immutable permission set is required"
            )
        for permission in self.permissions:
            validate_admin_permission(permission)
        object.__setattr__(self, "reason", normalize_audit_reason(self.reason))
        timestamp = normalize_utc_timestamp(self.recorded_at)
        object.__setattr__(self, "recorded_at", timestamp)


@dataclass(frozen=True, slots=True)
class PermissionChangeResult:
    access: AdministrativeAccess
    audit_record: PermissionAuditRecord | None


def _authorized_target(
    request: PermissionAuditRecord,
    actor_access: AdministrativeAccess | None,
    target_access: AdministrativeAccess | None,
) -> AdministrativeAccess:
    if not has_administrative_permission(
        request.actor_user_id, actor_access, AdminPermission.MANAGE_MODERATORS
    ):
        raise PermissionError("Moderator management permission is required")
    assert_not_protected_super_moderator_target(target_access)
    if request.actor_user_id == request.target_user_id:
        raise PermissionError("Cannot change own permissions")
    if target_access is None:
        return AdministrativeAccess(request.target_user_id)
    if target_access.user_id != request.target_user_id:
        raise IdentityValidationError("Administrative access belongs to another user")
    return target_access


def grant_moderator_permissions(
    *,
    actor_user_id: UserId,
    actor_access: AdministrativeAccess | None,
    target_user_id: UserId,
    target_access: AdministrativeAccess | None,
    permissions: frozenset[AdminPermission],
    reason: str,
    recorded_at: datetime,
) -> PermissionChangeResult:
    request = PermissionAuditRecord(
        actor_user_id,
        target_user_id,
        PermissionAuditAction.GRANT,
        permissions,
        reason,
        recorded_at,
    )
    current = _authorized_target(request, actor_access, target_access)
    if not permissions <= DELEGABLE_MODERATOR_PERMISSIONS:
        raise IdentityValidationError(
            "Only ordinary moderator permissions are delegable"
        )
    added = permissions - current.permissions
    if not added:
        return PermissionChangeResult(current, None)
    updated = replace(current, permissions=current.permissions | added)
    return PermissionChangeResult(updated, replace(request, permissions=added))


def revoke_moderator_permissions(
    *,
    actor_user_id: UserId,
    actor_access: AdministrativeAccess | None,
    target_user_id: UserId,
    target_access: AdministrativeAccess | None,
    permissions: frozenset[AdminPermission],
    reason: str,
    recorded_at: datetime,
) -> PermissionChangeResult:
    request = PermissionAuditRecord(
        actor_user_id,
        target_user_id,
        PermissionAuditAction.REVOKE,
        permissions,
        reason,
        recorded_at,
    )
    current = _authorized_target(request, actor_access, target_access)
    removed = current.permissions & permissions
    if not removed:
        return PermissionChangeResult(current, None)
    updated = replace(current, permissions=current.permissions - removed)
    return PermissionChangeResult(updated, replace(request, permissions=removed))
