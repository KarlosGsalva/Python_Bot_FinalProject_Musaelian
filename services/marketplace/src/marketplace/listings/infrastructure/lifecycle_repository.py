"""Persist listing lifecycle transitions, admin audits and outbox events atomically."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Self
from uuid import uuid4

from psycopg.errors import UniqueViolation
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marketplace.discovery.infrastructure.repository import (
    PostgresCityCatalogRepository,
)
from marketplace.identity.infrastructure.permissions import (
    PostgresAdministrativeAccessRepository,
)
from marketplace.listings.application.lifecycle_ports import (
    ListingLifecycleRepository,
    ListingLifecycleUnitOfWork,
)
from marketplace.listings.application.ports import ConcurrentListingUpdateError
from marketplace.listings.domain.eligibility import (
    ListingAdminAuditRecord,
    ListingLifecycleEventIntent,
)
from marketplace.listings.infrastructure.outbox_mapping import lifecycle_outbox_event
from marketplace.listings.infrastructure.submission_repository import (
    PostgresListingStateStore,
)
from marketplace.listings.infrastructure.tables import listing_admin_audit_records
from marketplace.listings.infrastructure.uow import PostgresListingTransaction
from marketplace.outbox.domain import OutboxEventId
from marketplace.outbox.infrastructure.repository import PostgresOutboxRepository


class PostgresListingLifecycleRepository(
    PostgresListingStateStore, ListingLifecycleRepository
):
    def __init__(
        self,
        session: AsyncSession,
        *,
        outbox: PostgresOutboxRepository,
        clock: Callable[[], datetime],
        event_id_factory: Callable[[], OutboxEventId],
        correlation_id: str | None,
    ) -> None:
        super().__init__(session, ConcurrentListingUpdateError)
        self._outbox = outbox
        self._clock = clock
        self._event_id_factory = event_id_factory
        self._correlation_id = correlation_id

    async def add_admin_audit(self, audit_record: ListingAdminAuditRecord) -> None:
        try:
            await self._session.execute(
                listing_admin_audit_records.insert().values(
                    audit_id=audit_record.audit_id.value,
                    listing_id=audit_record.listing_id.value,
                    actor_user_id=audit_record.actor_user_id.value,
                    action=audit_record.action.value,
                    reason=audit_record.reason,
                    recorded_at=audit_record.recorded_at,
                )
            )
        except IntegrityError as error:
            if (
                isinstance(error.orig, UniqueViolation)
                and error.orig.diag.constraint_name
                == "listing_admin_audit_records_pkey"
            ):
                raise ConcurrentListingUpdateError(
                    "Administrative audit record already exists"
                ) from error
            raise

    async def add_lifecycle_event(
        self, event_intent: ListingLifecycleEventIntent
    ) -> None:
        await self._outbox.add(
            lifecycle_outbox_event(
                event_intent,
                event_id=self._event_id_factory(),
                created_at=self._clock(),
                correlation_id=self._correlation_id,
            )
        )


class PostgresListingLifecycleUnitOfWork(
    PostgresListingTransaction, ListingLifecycleUnitOfWork
):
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
    def cities(self) -> PostgresCityCatalogRepository:
        return self._cities

    @property
    def lifecycle(self) -> PostgresListingLifecycleRepository:
        return self._lifecycle

    async def __aenter__(self) -> Self:
        await super().__aenter__()
        self._administrative_access = PostgresAdministrativeAccessRepository(
            self._session, self._clock
        )
        self._cities = PostgresCityCatalogRepository(self._session)
        self._lifecycle = PostgresListingLifecycleRepository(
            self._session,
            outbox=PostgresOutboxRepository(self._session),
            clock=self._clock,
            event_id_factory=self._event_id_factory,
            correlation_id=self._correlation_id,
        )
        return self
