"""Transactional listing draft persistence for application tests."""

from collections.abc import Awaitable, Callable
from types import TracebackType

from marketplace.discovery.application.catalog import CityCatalogPort
from marketplace.identity.application.ports import (
    IdentityRepository,
    IdentityUnitOfWork,
)
from marketplace.identity.domain.values import UserId
from marketplace.listings.application.ports import (
    ConcurrentListingUpdateError,
    ListingDraftRepository,
    ListingDraftUnitOfWork,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.values import ListingId


class InMemoryListingDraftRepository(ListingDraftRepository):
    def __init__(
        self,
        drafts: dict[ListingId, ListingDraft],
        *,
        require_active: Callable[[], None],
        before_save: Callable[[], Awaitable[None]] | None,
    ) -> None:
        self._committed = drafts
        self._require_active = require_active
        self._before_save = before_save
        self._observed: dict[ListingId, ListingDraft | None] = {}
        self._staged: dict[ListingId, ListingDraft] = {}

    async def get_by_id(self, listing_id: ListingId) -> ListingDraft | None:
        self._require_active()
        observed = self._observed.setdefault(
            listing_id, self._committed.get(listing_id)
        )
        return self._staged.get(listing_id, observed)

    async def list_by_owner(self, owner_user_id: UserId) -> tuple[ListingDraft, ...]:
        self._require_active()
        return tuple(
            draft
            for draft in (self._committed | self._staged).values()
            if draft.owner_user_id == owner_user_id
        )

    async def add(self, draft: ListingDraft) -> None:
        if await self.get_by_id(draft.listing_id) is not None:
            raise ConcurrentListingUpdateError("Draft ID is already in use")
        self._staged[draft.listing_id] = draft

    async def save(self, draft: ListingDraft) -> None:
        self._require_active()
        if self._before_save is not None:
            await self._before_save()
        observed = self._observed[draft.listing_id]
        if observed is None or self._committed.get(draft.listing_id) is not observed:
            raise ConcurrentListingUpdateError("Draft changed before save")
        self._staged[draft.listing_id] = draft

    def commit(self) -> None:
        for listing_id in self._staged:
            if self._committed.get(listing_id) is not self._observed[listing_id]:
                raise ConcurrentListingUpdateError("Draft changed before commit")
        self._committed.update(self._staged)
        self.rollback()

    def rollback(self) -> None:
        self._staged.clear()
        self._observed.clear()


class InMemoryListingDraftUnitOfWork(ListingDraftUnitOfWork):
    def __init__(
        self,
        identity_uow: IdentityUnitOfWork,
        cities: CityCatalogPort,
        drafts: dict[ListingId, ListingDraft],
        *,
        before_save: Callable[[], Awaitable[None]] | None = None,
        fail_on_commit: bool = False,
    ) -> None:
        self._identity_uow = identity_uow
        self._cities = cities
        self._drafts = InMemoryListingDraftRepository(
            drafts, require_active=self._require_active, before_save=before_save
        )
        self._fail_on_commit = fail_on_commit
        self._active = False
        self.commits = 0

    @property
    def identities(self) -> IdentityRepository:
        return self._identity_uow.identities

    @property
    def cities(self) -> CityCatalogPort:
        return self._cities

    @property
    def drafts(self) -> ListingDraftRepository:
        return self._drafts

    async def __aenter__(self) -> InMemoryListingDraftUnitOfWork:
        await self._identity_uow.__aenter__()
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
        await self._identity_uow.__aexit__(exc_type, exc_value, traceback)

    async def commit(self) -> None:
        self._require_active()
        if self._fail_on_commit:
            raise RuntimeError("Injected draft commit failure")
        self._drafts.commit()
        self.commits += 1

    async def rollback(self) -> None:
        self._require_active()
        self._drafts.rollback()

    def _require_active(self) -> None:
        if not self._active:
            raise RuntimeError("Listing draft unit of work must be active")
