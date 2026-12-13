"""Single-snapshot reads and optimistic draft writes in one transaction."""

from psycopg.errors import UniqueViolation
from sqlalchemy import Select, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.identity.domain.values import UserId
from marketplace.listings.application.ports import (
    ConcurrentListingUpdateError,
    ListingDraftRepository,
)
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.values import ListingId
from marketplace.listings.infrastructure.mapping import (
    listing_values,
    photo_rows,
    restore_drafts,
)
from marketplace.listings.infrastructure.tables import listing_photos, listings

_DRAFTS_WITH_PHOTOS = select(listings, listing_photos.c.file_id).outerjoin(
    listing_photos, listings.c.listing_id == listing_photos.c.listing_id
)


class PostgresListingDraftRepository(ListingDraftRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._snapshots: dict[ListingId, tuple[int, ListingDraft]] = {}

    async def get_by_id(self, listing_id: ListingId) -> ListingDraft | None:
        drafts = await self._load(
            _DRAFTS_WITH_PHOTOS.where(
                listings.c.listing_id == listing_id.value
            ).order_by(listing_photos.c.position)
        )
        return drafts[0] if drafts else None

    async def list_by_owner(self, owner_user_id: UserId) -> tuple[ListingDraft, ...]:
        return await self._load(
            _DRAFTS_WITH_PHOTOS.where(
                listings.c.owner_user_id == owner_user_id.value
            ).order_by(
                listings.c.created_at, listings.c.listing_id, listing_photos.c.position
            )
        )

    async def _load(
        self, statement: Select[tuple[object, ...]]
    ) -> tuple[ListingDraft, ...]:
        result = await self._session.execute(statement)
        snapshots = restore_drafts(result.mappings())
        for version, draft in snapshots:
            self._snapshots[draft.listing_id] = (version, draft)
        return tuple(draft for _, draft in snapshots)

    async def add(self, draft: ListingDraft) -> None:
        statement = listings.insert().values(
            listing_id=draft.listing_id.value,
            owner_user_id=draft.owner_user_id.value,
            created_at=draft.created_at,
            row_version=1,
            **listing_values(draft),
        )
        try:
            await self._session.execute(statement)
        except IntegrityError as error:
            if (
                isinstance(error.orig, UniqueViolation)
                and error.orig.diag.constraint_name == "listings_pkey"
            ):
                raise ConcurrentListingUpdateError(
                    "Listing draft already exists"
                ) from error
            raise
        await self._insert_photos(draft)
        self._snapshots[draft.listing_id] = (1, draft)

    async def save(self, draft: ListingDraft) -> None:
        snapshot = self._snapshots.get(draft.listing_id)
        if snapshot is None:
            raise ConcurrentListingUpdateError(
                "Listing draft was not loaded for update"
            )
        expected, previous = snapshot
        connection = await self._session.connection()
        result = await connection.execute(
            listings.update()
            .where(
                listings.c.listing_id == draft.listing_id.value,
                listings.c.row_version == expected,
            )
            .values(row_version=listings.c.row_version + 1, **listing_values(draft))
        )
        if result.rowcount != 1:
            raise ConcurrentListingUpdateError("Listing draft changed concurrently")
        if draft.photos != previous.photos:
            await self._session.execute(
                listing_photos.delete().where(
                    listing_photos.c.listing_id == draft.listing_id.value
                )
            )
            await self._insert_photos(draft)
        self._snapshots[draft.listing_id] = (expected + 1, draft)

    async def _insert_photos(self, draft: ListingDraft) -> None:
        if draft.photos:
            await self._session.execute(listing_photos.insert(), photo_rows(draft))
