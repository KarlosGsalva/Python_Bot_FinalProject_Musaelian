"""ID-007 permission transitions and immutable audit values."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from typing import cast
from uuid import UUID

import pytest

from marketplace.identity.domain.grants import (
    PermissionAuditAction,
    PermissionAuditRecord,
    grant_moderator_permissions,
    normalize_audit_reason,
    revoke_moderator_permissions,
)
from marketplace.identity.domain.permissions import (
    ALL_ADMIN_PERMISSIONS,
    AdministrativeAccess,
    AdminPermission,
    ProtectedSuperModeratorTargetError,
)
from marketplace.identity.domain.values import IdentityValidationError, UserId

OWNER = UserId(UUID(int=1))
TARGET = UserId(UUID(int=2))
SUPER = AdministrativeAccess(OWNER, True, ALL_ADMIN_PERMISSIONS)
LISTINGS = frozenset({AdminPermission.MODERATE_LISTINGS})
NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize("reason", ["x", "x" * 500])
def test_reason_length_applies_after_trimming(reason: str) -> None:
    assert normalize_audit_reason(f"  {reason}  ") == reason


@pytest.mark.parametrize(
    "reason", [None, "", "   ", "x" * 501, "\nx", "x\t", "a\x00b", "x\u2028", "\u2029y"]
)
def test_invalid_reason(reason: object) -> None:
    with pytest.raises(IdentityValidationError):
        normalize_audit_reason(cast(str, reason))


def test_audit_record_is_normalized_and_immutable() -> None:
    timestamp = NOW.replace(tzinfo=timezone(timedelta(0), "zero"))
    record = PermissionAuditRecord(
        OWNER, TARGET, PermissionAuditAction.GRANT, LISTINGS, "  Staffing  ", timestamp
    )
    assert record.reason == "Staffing"
    assert record.recorded_at.tzinfo is UTC
    for attribute in ("reason", "permissions", "actor_user_id"):
        with pytest.raises(FrozenInstanceError):
            setattr(record, attribute, "changed")


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("actor_user_id", OWNER.value),
        ("target_user_id", TARGET.value),
        ("action", "GRANT"),
        ("permissions", set(LISTINGS)),
        ("permissions", frozenset()),
        ("permissions", frozenset({"MODERATE_LISTINGS"})),
        ("reason", " "),
        ("recorded_at", "today"),
        ("recorded_at", NOW.replace(tzinfo=timezone(timedelta(hours=1)))),
    ],
)
def test_audit_record_validates_all_fields(field: str, invalid: object) -> None:
    record = PermissionAuditRecord(
        OWNER, TARGET, PermissionAuditAction.REVOKE, LISTINGS, "Rotation", NOW
    )
    with pytest.raises(IdentityValidationError):
        replace(record, **{field: invalid})


@pytest.mark.parametrize("revoke", [False, True])
@pytest.mark.parametrize(
    ("actor_id", "actor_access", "target_access", "error"),
    [
        (OWNER, None, None, PermissionError),
        (UserId(UUID(int=3)), SUPER, None, PermissionError),
        (OWNER, SUPER, AdministrativeAccess(OWNER), IdentityValidationError),
        (OWNER, SUPER, "invalid", IdentityValidationError),
        (OWNER, "invalid", None, IdentityValidationError),
        (
            OWNER,
            SUPER,
            AdministrativeAccess(TARGET, True, ALL_ADMIN_PERMISSIONS),
            ProtectedSuperModeratorTargetError,
        ),
    ],
)
def test_change_checks_access_and_user_binding(
    revoke: bool,
    actor_id: UserId,
    actor_access: AdministrativeAccess | None,
    target_access: AdministrativeAccess | None,
    error: type[Exception],
) -> None:
    change = revoke_moderator_permissions if revoke else grant_moderator_permissions
    with pytest.raises(error):
        change(
            actor_user_id=actor_id,
            actor_access=actor_access,
            target_user_id=TARGET,
            target_access=target_access,
            permissions=LISTINGS,
            reason="Rotation",
            recorded_at=NOW,
        )


def test_self_grant_denied_even_if_target_access_is_missing() -> None:
    with pytest.raises(PermissionError):
        grant_moderator_permissions(
            actor_user_id=OWNER,
            actor_access=SUPER,
            target_user_id=OWNER,
            target_access=None,
            permissions=LISTINGS,
            reason="Rotation",
            recorded_at=NOW,
        )


@pytest.mark.parametrize("revoke", [False, True])
@pytest.mark.parametrize(
    "actor_access", [None, AdministrativeAccess(TARGET, permissions=LISTINGS)]
)
@pytest.mark.parametrize("target_access", [None, AdministrativeAccess(OWNER), SUPER])
def test_unauthorized_change_does_not_reveal_protected_target(
    revoke: bool,
    actor_access: AdministrativeAccess | None,
    target_access: AdministrativeAccess | None,
) -> None:
    change = revoke_moderator_permissions if revoke else grant_moderator_permissions
    with pytest.raises(
        PermissionError, match="^Moderator management permission is required$"
    ) as exc:
        change(
            actor_user_id=TARGET,
            actor_access=actor_access,
            target_user_id=OWNER,
            target_access=target_access,
            permissions=LISTINGS,
            reason="Rotation",
            recorded_at=NOW,
        )
    assert type(exc.value) is PermissionError
