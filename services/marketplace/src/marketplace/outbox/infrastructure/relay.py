"""Crash-safe two-transaction outbox relay and bounded recovery runner."""

import asyncio
import math
from collections.abc import Callable
from datetime import UTC, datetime

from marketplace.outbox.application import (
    OutboxPublisher,
    OutboxRelayBatchResult,
    OutboxRelayPolicy,
    OutboxRelayUnitOfWorkFactory,
    PublishOutcomeStatus,
    PublishResult,
)
from marketplace.outbox.domain import (
    OutboxEvent,
    OutboxStatus,
    OutboxValidationError,
    normalize_outbox_label,
    normalize_outbox_timestamp,
)
from marketplace.outbox.infrastructure.relay_logging import log_relay_outcome

_MAX_POLL_INTERVAL_INT = 60
_MAX_POLL_INTERVAL_SECONDS = 60.0
_DEFAULT_POLICY = OutboxRelayPolicy()


def _validate_poll_interval(value: object) -> float:
    if isinstance(value, bool):
        raise OutboxValidationError("poll_interval_seconds must be numeric")
    if type(value) is int:
        if not 0 < value <= _MAX_POLL_INTERVAL_INT:
            raise OutboxValidationError("poll_interval_seconds must be in (0, 60]")
        return float(value)
    if (
        type(value) is not float
        or not math.isfinite(value)
        or not 0.0 < value <= _MAX_POLL_INTERVAL_SECONDS
    ):
        raise OutboxValidationError("poll_interval_seconds must be in (0, 60]")
    return value


class OutboxRelayRunner:
    """Claim pending outbox intents, publish outside DB locks, and fence outcomes."""

    def __init__(
        self,
        *,
        uow_factory: OutboxRelayUnitOfWorkFactory,
        publisher: OutboxPublisher,
        worker_id: str,
        policy: OutboxRelayPolicy = _DEFAULT_POLICY,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not callable(uow_factory) or not callable(clock) or publisher is None:
            raise OutboxValidationError("Relay dependencies must be provided")
        if not isinstance(policy, OutboxRelayPolicy):
            raise OutboxValidationError("policy must be an OutboxRelayPolicy")
        self._uow_factory = uow_factory
        self._publisher = publisher
        self._worker_id = normalize_outbox_label(worker_id, "worker_id", 64)
        self._policy = policy
        self._clock = clock

    async def relay_once(self) -> OutboxRelayBatchResult:
        claimed = await self._claim_batch()
        if not claimed:
            return OutboxRelayBatchResult()
        counts = {"published": 0, "unroutable": 0, "unknown": 0, "stale_fenced": 0}
        for event in claimed:
            outcome = await self._process_claimed(event)
            counts[outcome] += 1
        return OutboxRelayBatchResult(claimed=len(claimed), **counts)

    async def run_until_stopped(
        self, stop_event: asyncio.Event, *, poll_interval_seconds: float = 1.0
    ) -> None:
        interval = _validate_poll_interval(poll_interval_seconds)
        while not stop_event.is_set():
            batch = await self.relay_once()
            if stop_event.is_set():
                break
            if batch.claimed >= self._policy.batch_size:
                continue
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except TimeoutError:
                pass

    def _utc_now(self) -> datetime:
        return normalize_outbox_timestamp(self._clock(), "now")

    async def _claim_batch(self) -> tuple[OutboxEvent, ...]:
        claim_now = self._utc_now()
        async with self._uow_factory() as uow:
            claimed = await uow.outbox.claim_pending_batch(
                worker_id=self._worker_id,
                now=claim_now,
                lease_seconds=self._policy.lease_seconds,
                limit=self._policy.batch_size,
            )
            await uow.commit()
        return claimed

    def _validate_claimed_event(self, event: object) -> OutboxEvent:
        if (
            not isinstance(event, OutboxEvent)
            or event.status is not OutboxStatus.PENDING
            or event.locked_by != self._worker_id
            or event.lease_expires_at is None
            or event.publish_attempts < 1
        ):
            raise OutboxValidationError(
                "Claimed event must be PENDING and leased by this worker"
            )
        return event

    async def _process_claimed(self, raw_event: OutboxEvent) -> str:
        event = self._validate_claimed_event(raw_event)
        assert event.lease_expires_at is not None
        if self._utc_now() >= event.lease_expires_at:
            log_relay_outcome(event, outcome="lease_expired_before_publish")
            return "stale_fenced"
        result = await self._publisher.publish(event)
        if not isinstance(result, PublishResult):
            raise OutboxValidationError("Publisher must return a PublishResult")
        return await self._record_outcome(event, result)

    async def _record_outcome(self, event: OutboxEvent, result: PublishResult) -> str:
        done_now = self._utc_now()
        if result.status is PublishOutcomeStatus.ACCEPTED:
            return await self._record_accepted(event, done_now)
        return await self._record_failure(event, result, done_now)

    async def _record_accepted(self, event: OutboxEvent, done_now: datetime) -> str:
        async with self._uow_factory() as uow:
            updated = await uow.outbox.mark_published(
                event_id=event.event_id,
                worker_id=self._worker_id,
                claimed_attempt=event.publish_attempts,
                published_at=done_now,
            )
            await uow.commit()
        log_relay_outcome(
            event, outcome="published" if updated else "broker_accepted_stale_fenced"
        )
        return "published" if updated else "stale_fenced"

    async def _record_failure(
        self, event: OutboxEvent, result: PublishResult, done_now: datetime
    ) -> str:
        assert result.error_code is not None
        async with self._uow_factory() as uow:
            updated = await uow.outbox.release_lease(
                event_id=event.event_id,
                worker_id=self._worker_id,
                claimed_attempt=event.publish_attempts,
                next_attempt_at=self._policy.next_attempt_at(
                    now=done_now, publish_attempts=event.publish_attempts
                ),
                error_code=result.error_code,
            )
            await uow.commit()
        if not updated:
            log_relay_outcome(
                event, outcome="retry_stale_fenced", error_code=result.error_code
            )
            return "stale_fenced"
        outcome = (
            "unroutable"
            if result.status is PublishOutcomeStatus.UNROUTABLE
            else "unknown"
        )
        log_relay_outcome(event, outcome=outcome, error_code=result.error_code)
        return outcome
