"""Controlled provisioning for the configured project owner."""

from collections.abc import Callable

from marketplace.identity.application.ports import (
    IdentityUnitOfWork,
    UnregisteredUserError,
)
from marketplace.identity.domain.permissions import (
    AdministrativeAccess,
    bootstrap_super_moderator,
)
from marketplace.identity.domain.values import IdentityValidationError, TelegramUserId


class SuperModeratorBootstrapService:
    """Provision the sole supermoderator from trusted deployment configuration."""

    def __init__(
        self,
        uow_factory: Callable[[], IdentityUnitOfWork],
        *,
        owner_telegram_user_id: TelegramUserId | None = None,
    ) -> None:
        if not isinstance(owner_telegram_user_id, TelegramUserId):
            raise IdentityValidationError("A validated owner Telegram ID is required")
        self._uow_factory = uow_factory
        self._owner_telegram_user_id = owner_telegram_user_id

    async def bootstrap(self) -> AdministrativeAccess:
        async with self._uow_factory() as uow:
            owner_user = await uow.identities.get_by_telegram_user_id(
                self._owner_telegram_user_id
            )
            if owner_user is None:
                raise UnregisteredUserError(
                    "Supermoderator bootstrap requires registration"
                )

            repository = uow.administrative_access
            existing_super = await repository.get_super_moderator()
            existing_target = await repository.get_by_user_id(owner_user.user_id)
            provisioned = bootstrap_super_moderator(
                owner_user=owner_user,
                configured_owner_telegram_user_id=self._owner_telegram_user_id,
                existing_super_moderator=existing_super,
            )
            if provisioned != existing_target:
                await repository.save(provisioned)
                await uow.commit()
            return provisioned
