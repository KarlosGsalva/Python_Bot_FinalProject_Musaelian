"""Accept logical delivery work before acknowledging broker delivery."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from notification.delivery.application import ports
from notification.delivery.domain import values
from notification.delivery.domain.lifecycle import NotificationDeliveryJob
from notification.delivery.domain.policy import policy_for
from notification.delivery.domain.values import (
    LogicalNotificationIntent,
    NotificationJobId,
    require_type,
)


@dataclass(frozen=True, slots=True)
class AcceptNotificationIntentResult:
    job: NotificationDeliveryJob
    created: bool

    def __post_init__(self) -> None:
        require_type(self.job, NotificationDeliveryJob)
        require_type(self.created, bool)


class NotificationDeliveryAcceptanceService:
    def __init__(
        self,
        uow_factory: Callable[[], ports.NotificationDeliveryUnitOfWork],
        *,
        clock: Callable[[], datetime],
        job_id_factory: Callable[[], NotificationJobId],
    ) -> None:
        values.require(
            all(callable(dep) for dep in (uow_factory, clock, job_id_factory))
        )
        self._uow_factory = uow_factory
        self._clock = clock
        self._job_id_factory = job_id_factory

    async def accept_intent(
        self, intent: LogicalNotificationIntent
    ) -> AcceptNotificationIntentResult:
        require_type(intent, LogicalNotificationIntent)
        policy_for(intent.category)
        async with self._uow_factory() as uow:
            existing = await uow.jobs.get_by_source_event_id(intent.source_event_id)
            if existing is not None:
                return duplicate(existing, intent)
            job_id = self._job_id_factory()
            require_type(job_id, NotificationJobId)
            job = NotificationDeliveryJob(job_id, intent, values.utc(self._clock()))
            try:
                await uow.jobs.add(job)
                await uow.commit()
            except ports.DuplicateSourceEventError:
                pass  # Leave the failed transaction before reading the winner.
            else:
                return AcceptNotificationIntentResult(job, True)

        async with self._uow_factory() as fresh:
            winner = await fresh.jobs.get_by_source_event_id(intent.source_event_id)
            if winner is None:
                raise ports.ConcurrentNotificationUpdateError("Missing committed event")
            return duplicate(winner, intent)

    async def record_broker_acknowledgement(
        self, job_id: NotificationJobId, *, acknowledged_at: datetime | None = None
    ) -> NotificationDeliveryJob:
        """Record the immutable first broker ack, independently of Telegram.

        Replaying the same instant is read-only, even for terminal jobs.
        """
        require_type(job_id, NotificationJobId)
        at = values.utc(self._clock() if acknowledged_at is None else acknowledged_at)
        async with self._uow_factory() as uow:
            job = await uow.jobs.get_by_id(job_id)
            if job is None:
                raise ports.NotificationJobNotFoundError("Delivery job not found")
            values.at_or_after(at, job.accepted_at)
            updated = job.record_broker_delivery_acknowledgement(acknowledged_at=at)
            if updated is not job:
                await uow.jobs.save(updated)
                await uow.commit()
            return updated


def duplicate(
    existing: NotificationDeliveryJob, intent: LogicalNotificationIntent
) -> AcceptNotificationIntentResult:
    if existing.intent != intent:
        raise ports.ConflictingNotificationIntentError(
            "Conflicting notification intent"
        )
    return AcceptNotificationIntentResult(existing, False)
