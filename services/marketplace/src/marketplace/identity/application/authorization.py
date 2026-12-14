"""Use cases for current administrative and contextual resource authorization."""

from collections.abc import Callable

from marketplace.identity.application.ports import (
    AuthorizationDeniedError,
    IdentityRepository,
    IdentityUnitOfWork,
    UnregisteredUserError,
)
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.permissions import (
    AdminPermission,
    has_administrative_permission,
    is_resource_owner,
    is_resource_participant,
    validate_admin_permission,
)
from marketplace.identity.domain.user import (
    RegisteredUser,
    RegistrationState,
    registration_state,
)
from marketplace.identity.domain.values import (
    IdentityValidationError,
    TrustedTelegramIdentity,
    UserId,
)


def assert_claimed_actor(
    actor: TrustedTelegramIdentity, claimed_id: int | None
) -> None:
    if claimed_id is not None:
        actor.assert_actor_id(claimed_id)


def _validate_actor(actor: TrustedTelegramIdentity, claimed_id: int | None) -> None:
    if not isinstance(actor, TrustedTelegramIdentity):
        raise IdentityValidationError("A trusted Telegram identity is required")
    assert_claimed_actor(actor, claimed_id)


def validate_authorization_request(
    actor: TrustedTelegramIdentity,
    required_versions: RequiredLegalVersions,
    claimed_telegram_user_id: int | None,
) -> None:
    if not isinstance(required_versions, RequiredLegalVersions):
        raise IdentityValidationError("Validated legal versions are required")
    _validate_actor(actor, claimed_telegram_user_id)


async def require_current_actor(
    identities: IdentityRepository,
    actor: TrustedTelegramIdentity,
    required_versions: RequiredLegalVersions,
) -> RegisteredUser:
    """Require registration and current legal records for protected access."""
    user = await require_registered_user(
        identities, actor, reason="Protected access requires registration"
    )
    _require_current_legal_records(actor, user, required_versions)
    return user


async def require_registered_user(
    identities: IdentityRepository,
    actor: TrustedTelegramIdentity,
    *,
    reason: str,
) -> RegisteredUser:
    user = await identities.get_by_telegram_user_id(actor.telegram_user_id)
    if user is None:
        raise UnregisteredUserError(reason)
    return user


async def _require_current_user(
    uow: IdentityUnitOfWork,
    actor: TrustedTelegramIdentity,
    required_versions: RequiredLegalVersions,
) -> RegisteredUser:
    user = await require_registered_user(
        uow.identities, actor, reason="Authorization requires registration"
    )
    _require_current_legal_records(actor, user, required_versions)
    return user


def _require_current_legal_records(
    actor: TrustedTelegramIdentity,
    user: RegisteredUser,
    required_versions: RequiredLegalVersions,
) -> None:
    state = registration_state(actor, user, required_versions)
    if state is not RegistrationState.REGISTERED_CURRENT:
        raise AuthorizationDeniedError("Current legal records are required")


async def _require_admin_permission(
    uow: IdentityUnitOfWork, user_id: UserId, permission: AdminPermission
) -> None:
    access = await uow.administrative_access.get_by_user_id(user_id)
    if not has_administrative_permission(user_id, access, permission):
        raise AuthorizationDeniedError("Administrative permission denied")


class AuthorizationService:
    """Check current identity and grants in a fresh unit of work.

    Owning use cases supply resource relationships from authoritative records.
    Protected mutations must enforce authorization in their transaction.
    """

    def __init__(self, uow_factory: Callable[[], IdentityUnitOfWork]) -> None:
        self._uow_factory = uow_factory

    async def authorize_administrative_action(
        self,
        *,
        actor: TrustedTelegramIdentity,
        permission: AdminPermission,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> RegisteredUser:
        _validate_actor(actor, claimed_telegram_user_id)
        validate_admin_permission(permission)
        async with self._uow_factory() as uow:
            user = await _require_current_user(uow, actor, required_versions)
            await _require_admin_permission(uow, user.user_id, permission)
            return user

    async def authorize_resource_owner_action(
        self,
        *,
        actor: TrustedTelegramIdentity,
        resource_owner_user_id: UserId,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> RegisteredUser:
        _validate_actor(actor, claimed_telegram_user_id)
        async with self._uow_factory() as uow:
            user = await _require_current_user(uow, actor, required_versions)
            if not is_resource_owner(user.user_id, resource_owner_user_id):
                raise AuthorizationDeniedError("Resource ownership is required")
            return user

    async def authorize_resource_participant_action(
        self,
        *,
        actor: TrustedTelegramIdentity,
        participant_user_ids: frozenset[UserId],
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> RegisteredUser:
        _validate_actor(actor, claimed_telegram_user_id)
        async with self._uow_factory() as uow:
            user = await _require_current_user(uow, actor, required_versions)
            if not is_resource_participant(user.user_id, participant_user_ids):
                raise AuthorizationDeniedError("Resource participation is required")
            return user

    async def authorize_owner_or_admin_action(
        self,
        *,
        actor: TrustedTelegramIdentity,
        resource_owner_user_id: UserId,
        admin_permission: AdminPermission,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> RegisteredUser:
        _validate_actor(actor, claimed_telegram_user_id)
        validate_admin_permission(admin_permission)
        async with self._uow_factory() as uow:
            user = await _require_current_user(uow, actor, required_versions)
            if not is_resource_owner(user.user_id, resource_owner_user_id):
                await _require_admin_permission(uow, user.user_id, admin_permission)
            return user
