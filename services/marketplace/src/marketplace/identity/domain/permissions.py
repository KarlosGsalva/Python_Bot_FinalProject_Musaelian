"""Administrative grants and contextual resource authorization."""

from dataclasses import dataclass
from enum import Enum, auto

from marketplace.identity.domain.values import IdentityValidationError, UserId


class AdminPermission(Enum):
    MODERATE_LISTINGS = auto()
    MODERATE_REVIEWS = auto()
    RESOLVE_DISPUTES = auto()
    HANDLE_SAFETY_REPORTS = auto()
    ACCESS_PRIVATE_BOT_FEEDBACK = auto()
    PERFORM_DISPUTE_FALLBACK = auto()
    MANAGE_MODERATORS = auto()


ALL_ADMIN_PERMISSIONS = frozenset(AdminPermission)
DELEGABLE_MODERATOR_PERMISSIONS = frozenset(
    {
        AdminPermission.MODERATE_LISTINGS,
        AdminPermission.MODERATE_REVIEWS,
        AdminPermission.RESOLVE_DISPUTES,
        AdminPermission.HANDLE_SAFETY_REPORTS,
        AdminPermission.ACCESS_PRIVATE_BOT_FEEDBACK,
    }
)
SUPER_MODERATOR_ONLY_PERMISSIONS = frozenset(
    {AdminPermission.PERFORM_DISPUTE_FALLBACK, AdminPermission.MANAGE_MODERATORS}
)


class AdministrativeRole(Enum):
    NONE = auto()
    MODERATOR = auto()
    SUPER_MODERATOR = auto()


@dataclass(frozen=True, slots=True)
class AdministrativeAccess:
    """Effective administrative grants for one registered Marketplace user."""

    user_id: UserId
    is_super_moderator: bool = False
    permissions: frozenset[AdminPermission] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.user_id, UserId):
            raise IdentityValidationError("A validated internal user ID is required")
        if type(self.is_super_moderator) is not bool:
            raise IdentityValidationError("Supermoderator status must be a boolean")
        if type(self.permissions) is not frozenset or not all(
            isinstance(permission, AdminPermission) for permission in self.permissions
        ):
            raise IdentityValidationError("An immutable set of permissions is required")
        if self.is_super_moderator:
            if self.permissions != ALL_ADMIN_PERMISSIONS:
                raise IdentityValidationError("Supermoderators require all permissions")
        elif not self.permissions <= DELEGABLE_MODERATOR_PERMISSIONS:
            raise IdentityValidationError(
                "Ordinary grants must be delegable permissions"
            )

    @property
    def role(self) -> AdministrativeRole:
        if self.is_super_moderator:
            return AdministrativeRole.SUPER_MODERATOR
        if self.permissions:
            return AdministrativeRole.MODERATOR
        return AdministrativeRole.NONE

    def has_permission(self, permission: AdminPermission) -> bool:
        validate_admin_permission(permission)
        return permission in self.permissions


def validate_admin_permission(permission: AdminPermission) -> None:
    if not isinstance(permission, AdminPermission):
        raise IdentityValidationError(
            "An explicit administrative permission is required"
        )


def is_resource_owner(actor_user_id: UserId, resource_owner_user_id: UserId) -> bool:
    if not isinstance(actor_user_id, UserId) or not isinstance(
        resource_owner_user_id, UserId
    ):
        raise IdentityValidationError("Validated actor and owner IDs are required")
    return actor_user_id == resource_owner_user_id


def is_resource_participant(
    actor_user_id: UserId, participant_user_ids: frozenset[UserId]
) -> bool:
    if not isinstance(actor_user_id, UserId):
        raise IdentityValidationError("A validated actor user ID is required")
    if type(participant_user_ids) is not frozenset or not all(
        isinstance(user_id, UserId) for user_id in participant_user_ids
    ):
        raise IdentityValidationError("An immutable set of participant IDs is required")
    return actor_user_id in participant_user_ids


def has_administrative_permission(
    actor_user_id: UserId,
    access: AdministrativeAccess | None,
    permission: AdminPermission,
) -> bool:
    if not isinstance(actor_user_id, UserId):
        raise IdentityValidationError("A validated actor user ID is required")
    validate_admin_permission(permission)
    if access is None:
        return False
    if not isinstance(access, AdministrativeAccess):
        raise IdentityValidationError("Validated administrative access is required")
    return access.user_id == actor_user_id and access.has_permission(permission)
