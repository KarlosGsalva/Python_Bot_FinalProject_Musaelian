"""Read and persist listing submissions in an explicit PostgreSQL transaction."""

from typing import Self

from psycopg.errors import UniqueViolation
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from marketplace.listings.application.ports import ConcurrentListingUpdateError
from marketplace.listings.application.submission import (
    ListingSubmissionRepository,
    ListingSubmissionUnitOfWork,
)
from marketplace.listings.domain.submission import (
    ListingSubmission,
    ModerationListing,
    SubmissionId,
)
from marketplace.listings.domain.values import ListingId
from marketplace.listings.infrastructure.mapping import listing_values
from marketplace.listings.infrastructure.repository import (
    LISTINGS_WITH_PHOTOS,
    replace_listing_photos,
)
from marketplace.listings.infrastructure.submission_mapping import (
    restore_moderation_listing,
    restore_submission,
    serialize_submitted_content,
)
from marketplace.listings.infrastructure.tables import (
    listing_photos,
    listing_submissions,
    listings,
)
from marketplace.listings.infrastructure.uow import PostgresListingTransaction


def _moderation_listing_values(listing: ModerationListing) -> dict[str, object]:
    submission_id = listing.active_submission_id
    return {
        **listing_values(listing.draft),
        "status": listing.status.value,
        "content_version": listing.content_version,
        "approved_content_version": listing.approved_content_version,
        "is_active": listing.is_active,
        "is_restricted": listing.is_restricted,
        "active_submission_id": submission_id.value if submission_id else None,
    }


class PostgresListingStateStore:
    """Share listing snapshots and optimistic writes across submission and moderation."""

    def __init__(
        self, session: AsyncSession, conflict_error: type[RuntimeError]
    ) -> None:
        self._session = session
        self._conflict_error = conflict_error
        self._snapshots: dict[ListingId, tuple[int, ModerationListing]] = {}

    async def get_listing(self, listing_id: ListingId) -> ModerationListing | None:
        result = await self._session.execute(
            LISTINGS_WITH_PHOTOS.where(
                listings.c.listing_id == listing_id.value
            ).order_by(listing_photos.c.position)
        )
        rows = result.mappings().all()
        if not rows:
            return None
        snapshot = restore_moderation_listing(rows)
        self._snapshots[listing_id] = snapshot
        return snapshot[1]

    async def save_listing(self, listing: ModerationListing) -> None:
        snapshot = self._snapshots.get(listing.listing_id)
        if snapshot is None:
            raise self._conflict_error("Listing was not loaded for update")
        expected, previous = snapshot
        connection = await self._session.connection()
        result = await connection.execute(
            listings.update()
            .where(
                listings.c.listing_id == listing.listing_id.value,
                listings.c.row_version == expected,
            )
            .values(
                row_version=listings.c.row_version + 1,
                **_moderation_listing_values(listing),
            )
        )
        if result.rowcount != 1:
            raise self._conflict_error("Listing changed concurrently")
        if listing.draft.photos != previous.draft.photos:
            await replace_listing_photos(self._session, listing.draft)
        self._snapshots[listing.listing_id] = (expected + 1, listing)


class PostgresListingSubmissionRepository(
    PostgresListingStateStore, ListingSubmissionRepository
):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session, ConcurrentListingUpdateError)

    async def add_submission(self, submission: ListingSubmission) -> None:
        try:
            await self._session.execute(
                listing_submissions.insert().values(
                    submission_id=submission.submission_id.value,
                    listing_id=submission.listing_id.value,
                    owner_user_id=submission.owner_user_id.value,
                    content_version=submission.content_version,
                    status=submission.status.value,
                    content_snapshot=serialize_submitted_content(submission.content),
                    submitted_at=submission.submitted_at,
                    row_version=1,
                )
            )
        except IntegrityError as error:
            if isinstance(
                error.orig, UniqueViolation
            ) and error.orig.diag.constraint_name in (
                "listing_submissions_pkey",
                "uq_listing_one_pending_submission",
            ):
                raise ConcurrentListingUpdateError(
                    "Listing submission already exists"
                ) from error
            raise

    async def get_submission(
        self, submission_id: SubmissionId
    ) -> ListingSubmission | None:
        result = await self._session.execute(
            listing_submissions.select().where(
                listing_submissions.c.submission_id == submission_id.value
            )
        )
        row = result.mappings().one_or_none()
        return restore_submission(row) if row is not None else None


class PostgresListingSubmissionUnitOfWork(
    PostgresListingTransaction, ListingSubmissionUnitOfWork
):
    @property
    def submissions(self) -> PostgresListingSubmissionRepository:
        return self._submissions

    async def __aenter__(self) -> Self:
        await super().__aenter__()
        self._submissions = PostgresListingSubmissionRepository(self._session)
        return self
