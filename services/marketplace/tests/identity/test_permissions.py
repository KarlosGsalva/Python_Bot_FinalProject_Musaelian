from dataclasses import FrozenInstanceError, replace
from typing import cast
from uuid import UUID

import pytest

from marketplace.identity.domain.permissions import (
    ALL_ADMIN_PERMISSIONS,
    DELEGABLE_MODERATOR_PERMISSIONS,
    SUPER_MODERATOR_ONLY_PERMISSIONS,
    AdministrativeAccess,
    AdministrativeRole,
    AdminPermission,
    has_administrative_permission,
    is_resource_owner,
    is_resource_participant,
)
from marketplace.identity.domain.values import IdentityValidationError, UserId

ACTOR_ID = UserId(UUID(int=1))
OTHER_ID = UserId(UUID(int=2))
LISTINGS = AdminPermission.MODERATE_LISTINGS
DISPUTES = AdminPermission.RESOLVE_DISPUTES


def test_permission_partitions_match_the_approved_grants() -> None:
    assert DELEGABLE_MODERATOR_PERMISSIONS == {
        LISTINGS,
        AdminPermission.MODERATE_REVIEWS,
        DISPUTES,
        AdminPermission.HANDLE_SAFETY_REPORTS,
        AdminPermission.ACCESS_PRIVATE_BOT_FEEDBACK,
    }
    assert SUPER_MODERATOR_ONLY_PERMISSIONS == {
        AdminPermission.PERFORM_DISPUTE_FALLBACK,
        AdminPermission.MANAGE_MODERATORS,
    }
    assert ALL_ADMIN_PERMISSIONS == frozenset(AdminPermission)
    assert ALL_ADMIN_PERMISSIONS == (
        DELEGABLE_MODERATOR_PERMISSIONS | SUPER_MODERATOR_ONLY_PERMISSIONS
    )


def test_roles_follow_effective_permissions() -> None:
    ordinary = AdministrativeAccess(ACTOR_ID)
    moderator = replace(ordinary, permissions=frozenset({LISTINGS}))
    super_moderator = AdministrativeAccess(ACTOR_ID, True, ALL_ADMIN_PERMISSIONS)

    assert ordinary.role is AdministrativeRole.NONE
    assert moderator.role is AdministrativeRole.MODERATOR
    assert super_moderator.role is AdministrativeRole.SUPER_MODERATOR
    assert not ordinary.has_permission(LISTINGS)
    assert moderator.has_permission(LISTINGS)
    assert not moderator.has_permission(DISPUTES)
    assert all(super_moderator.has_permission(p) for p in AdminPermission)
    assert replace(moderator, permissions=frozenset()).role is AdministrativeRole.NONE


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("user_id", OTHER_ID),
        ("is_super_moderator", True),
        ("permissions", ALL_ADMIN_PERMISSIONS),
    ],
)
def test_administrative_access_is_immutable(field: str, value: object) -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(AdministrativeAccess(ACTOR_ID), field, value)


@pytest.mark.parametrize("permission", list(AdminPermission))
def test_super_moderator_requires_every_permission(permission: AdminPermission) -> None:
    with pytest.raises(IdentityValidationError):
        AdministrativeAccess(ACTOR_ID, True, ALL_ADMIN_PERMISSIONS - {permission})


@pytest.mark.parametrize(
    "permission",
    [AdminPermission.MANAGE_MODERATORS, AdminPermission.PERFORM_DISPUTE_FALLBACK],
)
def test_ordinary_grants_exclude_super_moderator_permissions(
    permission: AdminPermission,
) -> None:
    with pytest.raises(IdentityValidationError):
        AdministrativeAccess(ACTOR_ID, permissions=frozenset({LISTINGS, permission}))


@pytest.mark.parametrize(
    ("user_id", "super_moderator", "permissions"),
    [
        (ACTOR_ID.value, False, frozenset()),
        (ACTOR_ID, 1, ALL_ADMIN_PERMISSIONS),
        (ACTOR_ID, False, {LISTINGS}),
        (ACTOR_ID, False, frozenset({"MODERATE_LISTINGS"})),
    ],
)
def test_administrative_access_rejects_invalid_types(
    user_id: object, super_moderator: object, permissions: object
) -> None:
    with pytest.raises(IdentityValidationError):
        AdministrativeAccess(
            cast(UserId, user_id),
            cast(bool, super_moderator),
            cast(frozenset[AdminPermission], permissions),
        )


def test_contextual_resource_relationships() -> None:
    assert is_resource_owner(ACTOR_ID, ACTOR_ID)
    assert not is_resource_owner(ACTOR_ID, OTHER_ID)
    assert is_resource_participant(ACTOR_ID, frozenset({OTHER_ID, ACTOR_ID}))
    assert not is_resource_participant(ACTOR_ID, frozenset({OTHER_ID}))
    assert not is_resource_participant(ACTOR_ID, frozenset())


def test_resource_checks_reject_raw_ids_and_invalid_participant_sets() -> None:
    raw_id = cast(UserId, ACTOR_ID.value)
    with pytest.raises(IdentityValidationError):
        is_resource_owner(raw_id, ACTOR_ID)
    with pytest.raises(IdentityValidationError):
        is_resource_owner(ACTOR_ID, raw_id)
    with pytest.raises(IdentityValidationError):
        is_resource_participant(raw_id, frozenset({ACTOR_ID}))
    with pytest.raises(IdentityValidationError):
        is_resource_participant(ACTOR_ID, cast(frozenset[UserId], {ACTOR_ID}))
    with pytest.raises(IdentityValidationError):
        is_resource_participant(ACTOR_ID, frozenset({ACTOR_ID, raw_id}))


def test_permission_check_requires_access_bound_to_the_actor() -> None:
    access = AdministrativeAccess(ACTOR_ID, permissions=frozenset({LISTINGS}))
    assert has_administrative_permission(ACTOR_ID, access, LISTINGS)
    assert not has_administrative_permission(ACTOR_ID, access, DISPUTES)
    assert not has_administrative_permission(OTHER_ID, access, LISTINGS)
    assert not has_administrative_permission(ACTOR_ID, None, LISTINGS)


def test_permission_checks_reject_raw_ids_roles_and_permission_names() -> None:
    access = AdministrativeAccess(ACTOR_ID)
    invalid_permission = cast(AdminPermission, "MODERATE_LISTINGS")
    with pytest.raises(IdentityValidationError):
        access.has_permission(invalid_permission)
    with pytest.raises(IdentityValidationError):
        has_administrative_permission(ACTOR_ID, None, invalid_permission)
    with pytest.raises(IdentityValidationError):
        has_administrative_permission(cast(UserId, ACTOR_ID.value), access, LISTINGS)
    with pytest.raises(IdentityValidationError):
        has_administrative_permission(
            ACTOR_ID, cast(AdministrativeAccess, AdministrativeRole.MODERATOR), LISTINGS
        )
