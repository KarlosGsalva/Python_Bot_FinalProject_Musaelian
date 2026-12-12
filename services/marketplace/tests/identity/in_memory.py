"""Transactional in-memory identity persistence for application tests."""

from collections.abc import Callable
from types import TracebackType

from marketplace.identity.application.ports import (
    AdministrativeAccessRepository,
    ConcurrentIdentityUpdateError,
    IdentityRepository,
    IdentityUnitOfWork,
    PermissionAuditRepository,
)
from marketplace.identity.domain.grants import PermissionAuditRecord
from marketplace.identity.domain.permissions import (
    AdministrativeAccess,
    SuperModeratorAlreadyExistsError,
    assert_not_protected_super_moderator_target,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    DuplicateRegistrationError,
    TelegramUserId,
    UserId,
)


def _sole_super_moderator(
    access_by_user: dict[UserId, AdministrativeAccess],
) -> AdministrativeAccess | None:
    super_moderators = [
        access for access in access_by_user.values() if access.is_super_moderator
    ]
    if len(super_moderators) > 1:
        raise SuperModeratorAlreadyExistsError("A supermoderator already exists")
    return super_moderators[0] if super_moderators else None


class InMemoryAdministrativeAccessRepository(AdministrativeAccessRepository):
    def __init__(
        self,
        committed: dict[UserId, AdministrativeAccess],
        *,
        require_active: Callable[[], None],
        fail_on_save: bool,
    ) -> None:
        self.committed = committed
        self.lookups: list[UserId] = []
        self.saves = 0
        self._require_active = require_active
        self._fail_on_save = fail_on_save
        self._observed: dict[UserId, AdministrativeAccess | None] = {}
        self._staged: dict[UserId, AdministrativeAccess] = {}

    async def get_by_user_id(self, user_id: UserId) -> AdministrativeAccess | None:
        self._require_active()
        self.lookups.append(user_id)
        observed = self._observed.setdefault(user_id, self.committed.get(user_id))
        return self._staged.get(user_id, observed)

    async def get_super_moderator(self) -> AdministrativeAccess | None:
        self._require_active()
        return _sole_super_moderator(self.committed | self._staged)

    async def save(self, access: AdministrativeAccess) -> None:
        self._require_active()
        self.saves += 1
        self._observed.setdefault(access.user_id, self.committed.get(access.user_id))
        changes = self._staged | {access.user_id: access}
        self._validate_changes(changes)
        self._staged = changes
        if self._fail_on_save:
            raise RuntimeError("Injected administrative access save failure")

    def commit(self) -> None:
        if self._staged:
            self._validate_changes(self._staged)
            self.committed.update(self._staged)
        self.rollback()

    def rollback(self) -> None:
        self._staged.clear()
        self._observed.clear()

    def _validate_changes(self, changes: dict[UserId, AdministrativeAccess]) -> None:
        for user_id, access in changes.items():
            committed = self.committed.get(user_id)
            if committed is not self._observed[user_id]:
                raise ConcurrentIdentityUpdateError(
                    "Administrative access changed during update"
                )
            if not access.is_super_moderator:
                assert_not_protected_super_moderator_target(committed)
        _sole_super_moderator(self.committed | changes)


class InMemoryPermissionAuditRepository(PermissionAuditRepository):
    def __init__(
        self,
        committed: list[PermissionAuditRecord],
        *,
        require_active: Callable[[], None],
        fail_on_audit_add: bool,
    ) -> None:
        self.committed = committed
        self.adds = 0
        self._require_active = require_active
        self._fail_on_audit_add = fail_on_audit_add
        self._staged: list[PermissionAuditRecord] = []

    async def add(self, record: PermissionAuditRecord) -> None:
        self._require_active()
        self.adds += 1
        self._staged.append(record)
        if self._fail_on_audit_add:
            raise RuntimeError("Injected permission audit add failure")

    def commit(self) -> None:
        self.committed.extend(self._staged)
        self.rollback()

    def rollback(self) -> None:
        self._staged.clear()


class InMemoryIdentityUnitOfWork(IdentityUnitOfWork):
    def __init__(
        self,
        committed: dict[TelegramUserId, RegisteredUser] | None = None,
        *,
        administrative_access: dict[UserId, AdministrativeAccess] | None = None,
        permission_audits: list[PermissionAuditRecord] | None = None,
        fail_on_add: bool = False,
        fail_on_save: bool = False,
        fail_on_access_save: bool = False,
        fail_on_audit_add: bool = False,
        fail_on_commit: bool = False,
    ) -> None:
        self.committed = committed if committed is not None else {}
        self.fail_on_add = fail_on_add
        self.fail_on_save = fail_on_save
        self.fail_on_commit = fail_on_commit
        self.lookups: list[TelegramUserId] = []
        self.adds = 0
        self.saves = 0
        self.commits = 0
        self._staged: dict[TelegramUserId, RegisteredUser] = {}
        self._observed: dict[TelegramUserId, RegisteredUser | None] = {}
        self._insertions: set[TelegramUserId] = set()
        self._active = False
        self._configure_administration(
            administrative_access,
            permission_audits,
            fail_on_access_save,
            fail_on_audit_add,
        )

    def _configure_administration(
        self,
        administrative_access: dict[UserId, AdministrativeAccess] | None,
        permission_audits: list[PermissionAuditRecord] | None,
        fail_on_access_save: bool,
        fail_on_audit_add: bool,
    ) -> None:
        self.committed_administrative_access = (
            administrative_access if administrative_access is not None else {}
        )
        self._administrative_access = InMemoryAdministrativeAccessRepository(
            self.committed_administrative_access,
            require_active=self._require_active,
            fail_on_save=fail_on_access_save,
        )
        self.administrative_access_lookups = self._administrative_access.lookups
        self._permission_audits = InMemoryPermissionAuditRepository(
            permission_audits if permission_audits is not None else [],
            require_active=self._require_active,
            fail_on_audit_add=fail_on_audit_add,
        )

    @property
    def permission_audits(self) -> InMemoryPermissionAuditRepository:
        return self._permission_audits

    @property
    def identities(self) -> IdentityRepository:
        return self

    @property
    def administrative_access(self) -> AdministrativeAccessRepository:
        return self._administrative_access

    @property
    def administrative_access_saves(self) -> int:
        return self._administrative_access.saves

    async def __aenter__(self) -> InMemoryIdentityUnitOfWork:
        if self._active:
            raise RuntimeError("Identity unit of work is already active")
        self._active = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.rollback()
        self._active = False

    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId
    ) -> RegisteredUser | None:
        self._require_active()
        self.lookups.append(telegram_user_id)
        observed = self._observed.setdefault(
            telegram_user_id, self.committed.get(telegram_user_id)
        )
        return self._staged.get(telegram_user_id, observed)

    async def get_by_user_id(self, user_id: UserId) -> RegisteredUser | None:
        self._require_active()
        for telegram_id, user in (self.committed | self._staged).items():
            if user.user_id == user_id:
                return await self.get_by_telegram_user_id(telegram_id)
        return None

    async def add(self, user: RegisteredUser) -> None:
        self._require_active()
        self.adds += 1
        telegram_user_id = user.telegram_identity.telegram_user_id
        if telegram_user_id in self.committed or telegram_user_id in self._staged:
            raise DuplicateRegistrationError("Telegram user ID is already registered")
        self._staged[telegram_user_id] = user
        self._insertions.add(telegram_user_id)
        if self.fail_on_add:
            raise RuntimeError("Injected add failure")

    async def save(self, user: RegisteredUser) -> None:
        self._require_active()
        self.saves += 1
        telegram_user_id = user.telegram_identity.telegram_user_id
        observed = self._observed.setdefault(
            telegram_user_id, self.committed.get(telegram_user_id)
        )
        existing = self._staged.get(telegram_user_id, observed)
        if existing is None or existing.user_id != user.user_id:
            raise LookupError("Cannot save an unknown registered user")
        self._staged[telegram_user_id] = user
        if self.fail_on_save:
            raise RuntimeError("Injected save failure")

    async def commit(self) -> None:
        self._require_active()
        if self.fail_on_commit:
            raise RuntimeError("Injected commit failure")
        # Another unit of work can commit an insertion after this one stages it.
        if not self._insertions.isdisjoint(self.committed):
            raise DuplicateRegistrationError("Telegram user ID is already registered")
        for telegram_user_id in self._staged.keys() - self._insertions:
            if (
                self.committed.get(telegram_user_id)
                is not self._observed[telegram_user_id]
            ):
                raise ConcurrentIdentityUpdateError(
                    "Registered user changed during update"
                )
        self._administrative_access.commit()
        self._permission_audits.commit()
        self.committed.update(self._staged)
        self._staged.clear()
        self._observed.clear()
        self._insertions.clear()
        self.commits += 1

    async def rollback(self) -> None:
        self._require_active()
        self._staged.clear()
        self._observed.clear()
        self._insertions.clear()
        self._administrative_access.rollback()
        self._permission_audits.rollback()

    def _require_active(self) -> None:
        if not self._active:
            raise RuntimeError("Identity unit of work must be active")
