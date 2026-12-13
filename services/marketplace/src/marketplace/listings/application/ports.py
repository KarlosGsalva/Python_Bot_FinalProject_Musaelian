"""Transaction and repository contracts for private listing drafts."""

from types import TracebackType
from typing import Protocol

from marketplace.discovery.application.catalog import CityCatalogPort
from marketplace.identity.application.ports import IdentityRepository
from marketplace.identity.domain.values import UserId
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.values import ListingId


class ListingNotFoundError(LookupError):
    """The requested draft does not exist."""


class ListingAccessDeniedError(PermissionError):
    """The actor does not own the requested draft."""


class ConcurrentListingUpdateError(RuntimeError):
    """A concurrent draft change conflicts with the requested write."""


class ListingDraftRepository(Protocol):
    async def get_by_id(self, listing_id: ListingId) -> ListingDraft | None: ...

    async def list_by_owner(self, owner_user_id: UserId) -> tuple[ListingDraft, ...]:
        """Return drafts owned by the supplied user."""
        ...

    async def add(self, draft: ListingDraft) -> None: ...

    async def save(self, draft: ListingDraft) -> None:
        """Save against the draft read in this unit of work.

        Serialize the read and write or reject a stale snapshot with
        ConcurrentListingUpdateError here or at commit.
        """
        ...


class ListingDraftUnitOfWork(Protocol):
    @property
    def identities(self) -> IdentityRepository: ...

    @property
    def cities(self) -> CityCatalogPort: ...

    @property
    def drafts(self) -> ListingDraftRepository: ...

    async def __aenter__(self) -> ListingDraftUnitOfWork: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Roll back uncommitted changes and propagate errors."""
        ...

    async def commit(self) -> None:
        """Commit pending writes atomically."""
        ...

    async def rollback(self) -> None: ...
