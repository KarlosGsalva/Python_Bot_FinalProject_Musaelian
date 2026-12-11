"""Transactional in-memory identity persistence for application tests."""

from types import TracebackType

from marketplace.identity.application.ports import (
    AdministrativeAccessRepository,
    ConcurrentIdentityUpdateError,
    IdentityRepository,
    IdentityUnitOfWork,
)
from marketplace.identity.domain.permissions import AdministrativeAccess
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    DuplicateRegistrationError,
    TelegramUserId,
    UserId,
)


class InMemoryIdentityUnitOfWork(IdentityUnitOfWork):
    def __init__(
        self,
        committed: dict[TelegramUserId, RegisteredUser] | None = None,
        *,
        administrative_access: dict[UserId, AdministrativeAccess] | None = None,
        fail_on_add: bool = False,
        fail_on_save: bool = False,
        fail_on_commit: bool = False,
    ) -> None:
        self.committed = committed if committed is not None else {}
        self.committed_administrative_access = (
            administrative_access if administrative_access is not None else {}
        )
        self.fail_on_add = fail_on_add
        self.fail_on_save = fail_on_save
        self.fail_on_commit = fail_on_commit
        self.lookups: list[TelegramUserId] = []
        self.administrative_access_lookups: list[UserId] = []
        self.adds = 0
        self.saves = 0
        self.commits = 0
        self._staged: dict[TelegramUserId, RegisteredUser] = {}
        self._observed: dict[TelegramUserId, RegisteredUser | None] = {}
        self._insertions: set[TelegramUserId] = set()
        self._active = False

    @property
    def identities(self) -> IdentityRepository:
        return self

    @property
    def administrative_access(self) -> AdministrativeAccessRepository:
        return self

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

    async def get_by_user_id(self, user_id: UserId) -> AdministrativeAccess | None:
        self._require_active()
        self.administrative_access_lookups.append(user_id)
        return self.committed_administrative_access.get(user_id)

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

    def _require_active(self) -> None:
        if not self._active:
            raise RuntimeError("Identity unit of work must be active")
