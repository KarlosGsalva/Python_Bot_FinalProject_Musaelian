"""Transactional management of ordinary moderator permissions."""

from collections.abc import Callable
from datetime import datetime

from marketplace.identity.application import authorization, ports
from marketplace.identity.application.ports import AuthorizationDeniedError
from marketplace.identity.domain import grants, values
from marketplace.identity.domain import permissions as admin
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.user import RegistrationState, registration_state


def _validate_request(
    actor: values.TrustedTelegramIdentity,
    claimed_id: int | None,
    target_user_id: values.UserId,
) -> None:
    if not isinstance(actor, values.TrustedTelegramIdentity):
        raise values.IdentityValidationError("A trusted Telegram identity is required")
    authorization.assert_claimed_actor(actor, claimed_id)
    if not isinstance(target_user_id, values.UserId):
        raise values.IdentityValidationError("A validated target ID is required")


async def _authorize_management(
    uow: ports.IdentityUnitOfWork,
    actor: values.TrustedTelegramIdentity,
    target_user_id: values.UserId,
    required_versions: RequiredLegalVersions,
) -> admin.AdministrativeAccess:
    user = await authorization.require_registered_user(
        uow.identities, actor, reason="Moderator management requires registration"
    )
    if not isinstance(required_versions, RequiredLegalVersions):
        raise values.IdentityValidationError("Validated legal versions are required")
    state = registration_state(actor, user, required_versions)
    if state is not RegistrationState.REGISTERED_CURRENT:
        raise AuthorizationDeniedError("Current legal records are required")
    access = await uow.administrative_access.get_by_user_id(user.user_id)
    if access is None or not admin.has_administrative_permission(
        user.user_id, access, admin.AdminPermission.MANAGE_MODERATORS
    ):
        raise AuthorizationDeniedError("Moderator management permission is required")
    target = await uow.identities.get_by_user_id(target_user_id)
    if target is None or target.user_id != target_user_id:
        raise ports.UnregisteredUserError("A registered target is required")
    return access


async def _persist_change(
    uow: ports.IdentityUnitOfWork, result: grants.PermissionChangeResult
) -> None:
    if result.audit_record is not None:
        await uow.administrative_access.save(result.access)
        await uow.permission_audits.add(result.audit_record)
        await uow.commit()


class ModeratorGrantService:
    def __init__(
        self,
        uow_factory: Callable[[], ports.IdentityUnitOfWork],
        *,
        clock: Callable[[], datetime],
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    async def grant_permissions(
        self,
        *,
        actor: values.TrustedTelegramIdentity,
        target_user_id: values.UserId,
        permissions: frozenset[admin.AdminPermission],
        reason: str,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> grants.PermissionChangeResult:
        return await self._change(
            grants.PermissionAuditAction.GRANT,
            actor,
            target_user_id,
            permissions,
            reason,
            required_versions,
            claimed_telegram_user_id,
        )

    async def revoke_permissions(
        self,
        *,
        actor: values.TrustedTelegramIdentity,
        target_user_id: values.UserId,
        permissions: frozenset[admin.AdminPermission],
        reason: str,
        required_versions: RequiredLegalVersions,
        claimed_telegram_user_id: int | None = None,
    ) -> grants.PermissionChangeResult:
        return await self._change(
            grants.PermissionAuditAction.REVOKE,
            actor,
            target_user_id,
            permissions,
            reason,
            required_versions,
            claimed_telegram_user_id,
        )

    async def _change(
        self,
        action: grants.PermissionAuditAction,
        actor: values.TrustedTelegramIdentity,
        target_user_id: values.UserId,
        permissions: frozenset[admin.AdminPermission],
        reason: str,
        versions: RequiredLegalVersions,
        claimed_id: int | None,
    ) -> grants.PermissionChangeResult:
        _validate_request(actor, claimed_id, target_user_id)
        transition = (
            grants.grant_moderator_permissions
            if action is grants.PermissionAuditAction.GRANT
            else grants.revoke_moderator_permissions
        )
        async with self._uow_factory() as uow:
            manager = await _authorize_management(uow, actor, target_user_id, versions)
            access = uow.administrative_access
            result = transition(
                actor_user_id=manager.user_id,
                actor_access=manager,
                target_user_id=target_user_id,
                target_access=await access.get_by_user_id(target_user_id),
                permissions=permissions,
                reason=reason,
                recorded_at=self._clock(),
            )
            await _persist_change(uow, result)
            return result
