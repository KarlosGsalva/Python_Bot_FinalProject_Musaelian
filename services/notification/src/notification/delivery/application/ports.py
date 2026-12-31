"""Transactional persistence of notification delivery jobs and attempt history."""

from types import TracebackType
from typing import Protocol

from notification.delivery.domain.lifecycle import NotificationDeliveryJob
from notification.delivery.domain.return_outcomes import ReturnOutcomeIntent
from notification.delivery.domain.values import NotificationJobId, SourceEventId


class DuplicateSourceEventError(RuntimeError):
    """Persistence found an existing source event during add or commit."""


class ConflictingNotificationIntentError(RuntimeError):
    """A source event was reused with different intent."""


class ConcurrentNotificationUpdateError(RuntimeError):
    """Snapshot conflict, invalid progression or job/attempt identity collision."""


class NotificationJobNotFoundError(LookupError):
    """The requested delivery job does not exist."""


class NotificationDeliveryRepository(Protocol):
    async def get_by_id(
        self, job_id: NotificationJobId
    ) -> NotificationDeliveryJob | None: ...

    async def get_by_source_event_id(
        self, source_event_id: SourceEventId
    ) -> NotificationDeliveryJob | None: ...

    async def add(self, job: NotificationDeliveryJob) -> None:
        """Stage a new job including attempts. Check source uniqueness first.

        Raise DuplicateSourceEventError before checking job or global attempt
        identities, whose collisions raise ConcurrentNotificationUpdateError.
        """
        ...

    async def save(self, job: NotificationDeliveryJob) -> None:
        """Update against the snapshot read in this transaction.

        Preserve intent, accepted_at, completed history and the first broker ack.
        Only finish an active attempt with the same ID, number, channel, destination
        and start. Require globally unique attempt IDs and monotonic updated_at.
        Never shorten next_attempt_at or deferral_until for the same failure or
        deferral. Freeze terminal snapshots including attempts, evidence, reason
        and suppression/termination times except for a first late broker ack.
        Raise NotificationJobNotFoundError for absent jobs and
        ConcurrentNotificationUpdateError for stale or invalid updates.
        """
        ...


class NotificationDeliveryUnitOfWork(Protocol):
    @property
    def jobs(self) -> NotificationDeliveryRepository: ...

    async def __aenter__(self) -> NotificationDeliveryUnitOfWork: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Roll back outstanding writes and propagate exceptions."""
        ...

    async def commit(self) -> None:
        """Recheck source uniqueness first, then all snapshots and indexes.

        Publish all writes atomically or roll back completely on failure.
        """
        ...

    async def rollback(self) -> None: ...


class DuplicateReturnOutcomeEventError(RuntimeError):
    """The return-outcome event ID already exists, even if its payload matches."""


class ReturnOutcomePortUnavailableError(RuntimeError):
    """Required return feedback cannot be decided or staged safely."""


class ReturnOutcomeIntentRepository(Protocol):
    async def add(self, intent: ReturnOutcomeIntent) -> None:
        """Stage a fact in the same transaction as the completed attempt.

        Reject duplicate event IDs with DuplicateReturnOutcomeEventError; reject
        repeated attempts or mismatched completion facts with ConcurrentNotificationUpdateError.
        Recheck conflicts before publishing either the job or the fact.
        """
        ...


class ReturnOutcomeDeliveryUnitOfWork(NotificationDeliveryUnitOfWork, Protocol):
    @property
    def return_outcomes(self) -> ReturnOutcomeIntentRepository: ...
