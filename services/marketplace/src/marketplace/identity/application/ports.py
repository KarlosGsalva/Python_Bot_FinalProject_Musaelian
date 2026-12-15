"""Identity application ports, results, and errors."""

from dataclasses import dataclass
from types import TracebackType
from typing import Protocol

from marketplace.identity.domain.grants import PermissionAuditRecord
from marketplace.identity.domain.permissions import AdministrativeAccess
from marketplace.identity.domain.user import RegisteredUser, RegistrationState
from marketplace.identity.domain.values import TelegramUserId, UserId


class UnregisteredUserError(LookupError):
    """A required Marketplace user is not registered."""


class ProfileAccessDeniedError(PermissionError):
    """The requested profile does not belong to the trusted actor."""


class ProtectedReadAccessDeniedError(PermissionError):
    """The registered actor lacks current legal records or operation authorization."""


class AuthorizationDeniedError(PermissionError):
    """Current legal records or operation authority are missing."""


class ConcurrentIdentityUpdateError(RuntimeError):
    """An identity update conflicts with a concurrently committed update."""


class IdentityLookup(Protocol):
    async def get_by_telegram_user_id(
        self, telegram_user_id: TelegramUserId, /
    ) -> RegisteredUser | None: ...


class IdentityRepository(IdentityLookup, Protocol):
    """Access registered users within the active unit of work."""

    async def get_by_user_id(self, user_id: UserId) -> RegisteredUser | None: ...

    async def add(self, user: RegisteredUser) -> None:
        """Insert a user, raising DuplicateRegistrationError on a Telegram ID conflict."""
        ...

    async def save(self, user: RegisteredUser) -> None:
        """Save an update based on the user read in this unit of work.

        Serialize the read-modify-write sequence or reject a stale snapshot
        with ConcurrentIdentityUpdateError here or at commit.
        """
        ...


class AdministrativeAccessRepository(Protocol):
    """Access current effective grants within the active unit of work."""

    async def get_by_user_id(self, user_id: UserId) -> AdministrativeAccess | None: ...

    async def get_super_moderator(self) -> AdministrativeAccess | None: ...

    async def save(self, access: AdministrativeAccess) -> None:
        """Persist a grant change with sole-supermoderator and stale-write checks.

        Raise SuperModeratorAlreadyExistsError for a competing appointment or
        ConcurrentIdentityUpdateError for a stale update here or at commit.
        """
        ...


class PermissionAuditRepository(Protocol):
    """Append immutable permission changes in the active transaction."""

    async def add(self, record: PermissionAuditRecord) -> None: ...


class IdentityUnitOfWork(Protocol):
    """Atomically persist identity, administrative access and audit changes."""

    @property
    def identities(self) -> IdentityRepository: ...

    @property
    def administrative_access(self) -> AdministrativeAccessRepository: ...

    @property
    def permission_audits(self) -> PermissionAuditRepository: ...

    async def __aenter__(self) -> IdentityUnitOfWork: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Roll back uncommitted work and propagate any exception."""
        ...

    async def commit(self) -> None:
        """Commit atomically, raising DuplicateRegistrationError on an insert conflict."""
        ...

    async def rollback(self) -> None: ...


@dataclass(frozen=True, slots=True)
class EntryResult:
    state: RegistrationState
    user: RegisteredUser | None
