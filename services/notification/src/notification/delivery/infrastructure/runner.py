"""Run leased work without database transactions spanning external calls."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from notification.delivery.application import ports
from notification.delivery.application import worker_ports as wp
from notification.delivery.application.worker import (
    NotificationDeliveryWorkerService as Worker,
)
from notification.delivery.application.worker_outcomes import (
    ProcessDeliveryResult as Result,
)
from notification.delivery.application.worker_outcomes import WorkerOutcomeKind as Kind
from notification.delivery.domain import values as v
from notification.delivery.infrastructure import delivery_logging as dl
from notification.delivery.infrastructure.claims import (
    PostgresDeliveryClaimStore as Store,
)
from notification.delivery.infrastructure.leases import DeliveryClaimLease as Lease


class DeliveryLeaseVerificationError(RuntimeError):
    """The dispatch check failed before transport invocation."""


@dataclass
class LeasedTelegramDeliveryTransport:
    """Reject stale work after a pause before dispatch. Once transport begins,
    fencing cannot prevent external duplicates on ambiguous retries (NTF-007).
    """

    store: Store
    lease: Lease
    clock: Callable[[], datetime]
    inner: wp.TelegramDeliveryTransport
    failure: RuntimeError | None = field(default=None, init=False)

    async def _verify(self, request: wp.TelegramSendRequest) -> None:
        # Worker maps transport exceptions to UNKNOWN. Fail closed even when
        # verification itself raises, before the outcome transaction can open.
        self.failure = DeliveryLeaseVerificationError(
            "Delivery lease verification failed"
        )
        deadlines = await self.store.verify_active_attempt_lease(
            self.lease, request.attempt_id, now=self.clock()
        )
        fresh_now = v.utc(self.clock())
        if deadlines is None or fresh_now >= min(deadlines):
            self.failure = ports.ConcurrentNotificationUpdateError(
                "Stale delivery lease"
            )
            raise self.failure
        self.failure = None

    async def send(self, request: wp.TelegramSendRequest) -> wp.TelegramSendResult:
        if callable(getattr(type(self.inner), "send_guarded", None)):
            send_guarded = getattr(self.inner, "send_guarded", None)
            if callable(send_guarded):
                return await send_guarded(request, lambda: self._verify(request))
        await self._verify(request)
        return await self.inner.send(request)


@dataclass(frozen=True, slots=True)
class PostgresDeliveryWorkerRunner:
    store: Store
    revalidator: wp.DeliveryRevalidator
    transport: wp.TelegramDeliveryTransport
    worker_id: str
    clock: Callable[[], datetime]
    attempt_id_factory: Callable[[], v.DeliveryAttemptId]
    lease_duration: timedelta
    attempt_lease_duration: timedelta

    def __post_init__(self) -> None:
        v.require_machine_code(self.worker_id)
        v.require(isinstance(self.store, Store))
        v.require(callable(self.clock) and callable(self.attempt_id_factory))
        v.require(callable(getattr(self.revalidator, "revalidate", None)))
        v.require(callable(getattr(self.transport, "send", None)))
        for duration in (self.lease_duration, self.attempt_lease_duration):
            v.require_type(duration, timedelta)
            v.require(duration > timedelta(0))

    async def recover_interrupted(self, *, limit: int = 20) -> tuple[Result, ...]:
        results = await self.store.recover_interrupted_jobs(
            now=self.clock(),
            attempt_lease_duration=self.attempt_lease_duration,
            limit=limit,
        )
        for result in results:
            dl.log_worker_result(result, recovered_interrupted=True)
        return results

    async def run_batch(self, *, limit: int = 20) -> tuple[Result, ...]:
        leases = await self.store.claim_due_jobs(
            worker_id=self.worker_id,
            now=self.clock(),
            lease_duration=self.lease_duration,
            limit=limit,
        )
        results = []
        for index, lease in enumerate(leases):
            try:
                result = await self._process(lease)
                dl.log_worker_result(result)
                if result.kind in (
                    Kind.NOT_DUE_YET,
                    Kind.ALREADY_TERMINAL,
                    Kind.ALREADY_IN_PROGRESS,
                ):
                    await self.store.release_lease(lease)
                results.append(result)
            except (
                ports.ConcurrentNotificationUpdateError,
                ports.NotificationJobNotFoundError,
            ):
                await self.store.release_lease(lease)
            except (asyncio.CancelledError, DeliveryLeaseVerificationError) as error:
                await self._cleanup(leases[index:], error)
                raise
        return tuple(results)

    async def _cleanup(self, pending: tuple[Lease, ...], error: BaseException) -> None:
        for lease in pending:
            try:
                await self.store.release_lease(lease)
            except Exception:
                error.add_note("Lease cleanup failed; expiry will permit recovery")

    async def _process(self, lease: Lease) -> Result:
        guard = LeasedTelegramDeliveryTransport(
            self.store, lease, self.clock, self.transport
        )
        factory = self.store.leased_uow_factory(
            lease, clock=self.clock, attempt_lease_duration=self.attempt_lease_duration
        )

        def guarded_unit() -> ports.NotificationDeliveryUnitOfWork:
            if guard.failure is not None:
                raise guard.failure
            return factory()

        worker = Worker(
            guarded_unit,
            self.revalidator,
            guard,
            clock=self.clock,
            attempt_id_factory=self.attempt_id_factory,
        )
        return await worker.process_job(lease.job_id)
