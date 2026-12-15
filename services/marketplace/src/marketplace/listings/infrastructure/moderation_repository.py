"""Persist current listing moderation, decisions and outbox intent atomically."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Self
from uuid import uuid4

from psycopg.errors import UniqueViolation
from sqlalchemy import RowMapping, and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marketplace.identity.infrastructure.permissions import (
    PostgresAdministrativeAccessRepository,
)
from marketplace.listings.application.moderation_ports import (
    ModerationQueueEntry,
    ModerationRepository,
    ModerationUnitOfWork,
)
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.moderation import (
    ModerationConflictError,
    ModerationDecisionRecord,
    ModerationEventIntent,
)
from marketplace.listings.domain.submission import (
    ListingSubmission,
    SubmissionId,
    SubmissionStatus,
)
from marketplace.listings.infrastructure.outbox_mapping import moderation_outbox_event
from marketplace.listings.infrastructure.submission_mapping import restore_submission
from marketplace.listings.infrastructure.submission_repository import (
    PostgresListingStateStore,
)
from marketplace.listings.infrastructure.tables import (
    listing_moderation_decisions,
    listing_submissions,
    listings,
)
from marketplace.listings.infrastructure.uow import PostgresListingTransaction
from marketplace.outbox.domain import OutboxEventId
from marketplace.outbox.infrastructure.repository import PostgresOutboxRepository

_PENDING_QUEUE = (
    select(listing_submissions, listings.c.is_restricted)
    .join_from(
        listing_submissions,
        listings,
        and_(
            listings.c.listing_id == listing_submissions.c.listing_id,
            listings.c.status == ListingStatus.PENDING_MODERATION.value,
            listings.c.active_submission_id == listing_submissions.c.submission_id,
            listings.c.content_version == listing_submissions.c.content_version,
            listings.c.owner_user_id == listing_submissions.c.owner_user_id,
        ),
    )
    .where(listing_submissions.c.status == SubmissionStatus.PENDING.value)
    .order_by(
        listing_submissions.c.submitted_at.asc(),
        listing_submissions.c.submission_id.asc(),
    )
)


class PostgresModerationRepository(PostgresListingStateStore, ModerationRepository):
    def __init__(
        self,
        session: AsyncSession,
        *,
        outbox: PostgresOutboxRepository,
        clock: Callable[[], datetime],
        event_id_factory: Callable[[], OutboxEventId],
        correlation_id: str | None,
    ) -> None:
        super().__init__(session, ModerationConflictError)
        self._outbox = outbox
        self._clock = clock
        self._event_id_factory = event_id_factory
        self._correlation_id = correlation_id
        self._submissions: dict[SubmissionId, tuple[int, ListingSubmission]] = {}

    def _snapshot_submission(self, row: RowMapping) -> ListingSubmission:
        submission = restore_submission(row)
        self._submissions[submission.submission_id] = (row["row_version"], submission)
        return submission

    async def list_pending_queue_entries(self) -> tuple[ModerationQueueEntry, ...]:
        result = await self._session.execute(_PENDING_QUEUE)
        return tuple(
            ModerationQueueEntry(self._snapshot_submission(row), row["is_restricted"])
            for row in result.mappings()
        )

    async def get_submission(
        self, submission_id: SubmissionId
    ) -> ListingSubmission | None:
        result = await self._session.execute(
            listing_submissions.select().where(
                listing_submissions.c.submission_id == submission_id.value
            )
        )
        row = result.mappings().one_or_none()
        return self._snapshot_submission(row) if row is not None else None

    async def save_submission(self, submission: ListingSubmission) -> None:
        snapshot = self._submissions.get(submission.submission_id)
        if snapshot is None:
            raise ModerationConflictError("Submission was not loaded for update")
        expected, _ = snapshot
        columns = listing_submissions.c
        connection = await self._session.connection()
        result = await connection.execute(
            listing_submissions.update()
            .where(
                columns.submission_id == submission.submission_id.value,
                columns.status == SubmissionStatus.PENDING.value,
                columns.row_version == expected,
            )
            .values(status=submission.status.value, row_version=columns.row_version + 1)
        )
        if result.rowcount != 1:
            raise ModerationConflictError("Submission is no longer current and pending")
        self._submissions[submission.submission_id] = (expected + 1, submission)

    async def add_decision(self, decision: ModerationDecisionRecord) -> None:
        reason = decision.reason_code
        try:
            await self._session.execute(
                listing_moderation_decisions.insert().values(
                    decision_id=decision.decision_id.value,
                    submission_id=decision.submission_id.value,
                    listing_id=decision.listing_id.value,
                    content_version=decision.content_version,
                    moderator_user_id=decision.moderator_user_id.value,
                    outcome=decision.outcome.value,
                    reason_code=reason.value if reason is not None else None,
                    reason_text=decision.reason_text,
                    internal_note=decision.internal_note,
                    decided_at=decision.decided_at,
                )
            )
        except IntegrityError as error:
            if isinstance(
                error.orig, UniqueViolation
            ) and error.orig.diag.constraint_name in (
                "listing_moderation_decisions_submission_id_key",
                "listing_moderation_decisions_pkey",
            ):
                raise ModerationConflictError(
                    "Moderation decision already exists"
                ) from error
            raise

    async def add_event_intent(self, event_intent: ModerationEventIntent) -> None:
        await self._outbox.add(
            moderation_outbox_event(
                event_intent,
                event_id=self._event_id_factory(),
                created_at=self._clock(),
                correlation_id=self._correlation_id,
            )
        )


class PostgresModerationUnitOfWork(PostgresListingTransaction, ModerationUnitOfWork):
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        event_id_factory: Callable[[], OutboxEventId] = lambda: OutboxEventId(uuid4()),
        correlation_id: str | None = None,
    ) -> None:
        super().__init__(sessions, clock=clock)
        self._event_id_factory = event_id_factory
        self._correlation_id = correlation_id

    @property
    def administrative_access(self) -> PostgresAdministrativeAccessRepository:
        return self._administrative_access

    @property
    def moderation(self) -> PostgresModerationRepository:
        return self._moderation

    async def __aenter__(self) -> Self:
        await super().__aenter__()
        self._administrative_access = PostgresAdministrativeAccessRepository(
            self._session, self._clock
        )
        self._moderation = PostgresModerationRepository(
            self._session,
            outbox=PostgresOutboxRepository(self._session),
            clock=self._clock,
            event_id_factory=self._event_id_factory,
            correlation_id=self._correlation_id,
        )
        return self
