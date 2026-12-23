"""Message disposition, settlement, and post-ack persistence for RabbitMQ consumer."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial

from notification.delivery.application import ports
from notification.delivery.application.acceptance import (
    NotificationDeliveryAcceptanceService as AcceptanceService,
)
from notification.delivery.domain import values as v
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure import consumer_types as ct
from notification.delivery.infrastructure import delivery_logging as dl
from notification.delivery.infrastructure import envelope
from notification.rabbitmq.protocols import BrokerIncomingMessage

_WARN = partial(dl.warn_consumer, logging.getLogger(__name__))
_ACK_CONFLICTS = (v.NotificationStateError, ports.ConcurrentNotificationUpdateError)

type UoWFactory = Callable[[], ports.NotificationDeliveryUnitOfWork]
type ClockFn = Callable[[], datetime]


async def _reload_job(
    uow_factory: UoWFactory, job_id: v.NotificationJobId
) -> Job | None:
    try:
        async with uow_factory() as uow:
            return await uow.jobs.get_by_id(job_id)
    except Exception:
        _WARN("notification.consumer.post_ack_reload_failed")
        return None


async def _resolve_ack_conflict(
    uow_factory: UoWFactory, job_id: v.NotificationJobId, exc: Exception, attempt: int
) -> tuple[bool, Job | None]:
    reloaded = await _reload_job(uow_factory, job_id)
    if reloaded is not None and reloaded.has_broker_delivery_acknowledgement:
        return True, None
    can_retry = attempt == 0 and isinstance(
        exc, ports.ConcurrentNotificationUpdateError
    )
    return (False, reloaded) if (reloaded is not None and can_retry) else (False, None)


def _ack_timestamp(clock: ClockFn, accepted_at: datetime) -> datetime | None:
    try:
        return max(v.utc(clock()), accepted_at)
    except Exception:
        _WARN("notification.consumer.post_ack_persist_failed")
        return None


async def _record_broker_ack(
    acceptance: AcceptanceService, uow_factory: UoWFactory, job: Job, clock: ClockFn
) -> bool:
    """Persist local AMQP Basic.Ack evidence; never re-settles AMQP on failure."""
    if job.has_broker_delivery_acknowledgement:
        return True
    ack_at = _ack_timestamp(clock, job.accepted_at)
    if ack_at is None:
        return False
    current = job
    for attempt in range(2):
        try:
            await acceptance.record_broker_acknowledgement(
                current.job_id, acknowledged_at=ack_at
            )
            return True
        except _ACK_CONFLICTS as exc:
            ok, retry = await _resolve_ack_conflict(
                uow_factory, current.job_id, exc, attempt
            )
            if ok or retry is None:
                return ok
            current = retry
        except Exception:
            _WARN("notification.consumer.post_ack_persist_failed")
            return False
    return False


async def _settle_failure(
    action: Awaitable[object],
    outcome: ct.ConsumeOutcome,
    code: str,
    timeout: float,
    invalidate: ct.InvalidateFn,
) -> ct.ConsumeMessageResult:
    _WARN("notification.consumer.%s outcome_code=%s", outcome.value, code)
    if await ct.settle_action(action, timeout, invalidate):
        return ct.ConsumeMessageResult(outcome, outcome_code=code)
    return ct.ConsumeMessageResult(
        ct.ConsumeOutcome.AMBIGUOUS_SETTLEMENT,
        outcome_code=ct.AMBIGUOUS_SETTLEMENT_FAILURE,
    )


async def _ack_accepted(
    message: BrokerIncomingMessage,
    job: Job,
    created: bool,
    timeout: float,
    invalidate: ct.InvalidateFn,
) -> tuple[Job, bool] | ct.ConsumeMessageResult:
    if await ct.settle_action(message.ack(), timeout, invalidate):
        return job, created
    code = ct.AMBIGUOUS_BROKER_ACK
    _WARN("notification.consumer.ambiguous_ack outcome_code=%s", code)
    return ct.ConsumeMessageResult(
        ct.ConsumeOutcome.AMBIGUOUS_SETTLEMENT,
        outcome_code=code,
        job_id=job.job_id,
        created=created,
        broker_ack_recorded=False,
    )


async def _accept_intent(
    message: BrokerIncomingMessage,
    intent: v.LogicalNotificationIntent,
    acceptance: AcceptanceService,
    timeout: float,
    invalidate: ct.InvalidateFn,
) -> tuple[Job, bool] | ct.ConsumeMessageResult:
    try:
        accepted = await acceptance.accept_intent(intent)
    except ports.ConflictingNotificationIntentError:
        return await _settle_failure(
            message.reject(requeue=False),
            ct.ConsumeOutcome.PERMANENTLY_REJECTED,
            ct.CONFLICTING_NOTIFICATION_INTENT,
            timeout,
            invalidate,
        )
    except Exception:
        return await _settle_failure(
            message.nack(requeue=True),
            ct.ConsumeOutcome.TRANSIENT_FAILURE,
            ct.TRANSIENT_STORAGE_FAILURE,
            timeout,
            invalidate,
        )
    dl.log_consumer_acceptance(accepted.job, created=accepted.created)
    return await _ack_accepted(
        message, accepted.job, accepted.created, timeout, invalidate
    )


async def _accept_and_ack(
    message: BrokerIncomingMessage,
    acceptance: AcceptanceService,
    timeout: float,
    invalidate: ct.InvalidateFn,
) -> tuple[Job, bool] | ct.ConsumeMessageResult:
    try:
        intent = envelope.parse_moderation_envelope(message)
    except envelope.EnvelopeValidationError as exc:
        return await _settle_failure(
            message.reject(requeue=False),
            ct.ConsumeOutcome.PERMANENTLY_REJECTED,
            exc.outcome_code,
            timeout,
            invalidate,
        )
    with dl.correlation_scope(intent.correlation_id):
        return await _accept_intent(message, intent, acceptance, timeout, invalidate)


async def process_delivery_message(
    message: BrokerIncomingMessage,
    *,
    acceptance: AcceptanceService,
    uow_factory: UoWFactory,
    clock: ClockFn,
    timeout_seconds: float,
    invalidate: ct.InvalidateFn,
) -> ct.ConsumeMessageResult:
    """Validate, durably accept, manually ack, and persist local ack evidence."""
    once = ct.invalidate_once(invalidate)
    try:
        outcome = await _accept_and_ack(message, acceptance, timeout_seconds, once)
    except asyncio.CancelledError:
        await once()
        raise
    if isinstance(outcome, ct.ConsumeMessageResult):
        return outcome
    job, created = outcome
    with dl.correlation_scope(job.intent.correlation_id):
        recorded = await _record_broker_ack(acceptance, uow_factory, job, clock)
    return ct.ConsumeMessageResult(
        ct.ConsumeOutcome.ACCEPTED if created else ct.ConsumeOutcome.DUPLICATE,
        job_id=job.job_id,
        created=created,
        broker_ack_recorded=recorded,
    )
