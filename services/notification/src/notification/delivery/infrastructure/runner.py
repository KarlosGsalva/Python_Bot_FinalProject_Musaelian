"""Run leased work without database transactions spanning external calls."""

import asyncio
import errno
import socket
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import psycopg
from sqlalchemy import exc as sa_exc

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

_TRANSIENT_SQLSTATES = frozenset(
    "08000 08001 08003 08004 08006 08007 25P03 25P04 40001 40P01 "
    "53000 53100 53200 53300 55P03 57014 57P01 57P02 57P03 57P05 58030".split()
)
_TRANSIENT_OS_TYPES = (ConnectionError, TimeoutError, BlockingIOError, InterruptedError)
_TRANSIENT_OS_ERRNOS = frozenset(
    getattr(errno, name)
    for name in (
        "EAGAIN EWOULDBLOCK EINTR EPIPE ECONNABORTED ECONNRESET ECONNREFUSED "
        "ETIMEDOUT ENETDOWN ENETUNREACH ENETRESET EHOSTDOWN EHOSTUNREACH".split()
    )
)
_PERMANENT_PSYCOPG = (
    psycopg.ProgrammingError,
    psycopg.IntegrityError,
    psycopg.DataError,
    psycopg.NotSupportedError,
)
_PERMANENT_DB = (
    sa_exc.ProgrammingError,
    sa_exc.IntegrityError,
    sa_exc.DataError,
    sa_exc.NotSupportedError,
    *_PERMANENT_PSYCOPG,
)
_PSYCOPG_TIMEOUTS = (
    psycopg.errors.ConnectionTimeout,
    psycopg.errors.CancellationTimeout,
)
_CLEANUP_FAILED_NOTE = "Lease cleanup failed; expiry will permit recovery"


class DeliveryLeaseVerificationError(RuntimeError):
    """The dispatch check failed before transport invocation."""

    def __init__(
        self,
        message: str = "Delivery lease verification failed",
        *,
        transient: bool = False,
    ) -> None:
        if type(transient) is not bool:
            raise TypeError("Expected bool for transient")
        super().__init__(message)
        self.transient = transient


def _is_transient_os_error(exc: BaseException | None) -> bool:
    if isinstance(exc, _TRANSIENT_OS_TYPES):
        return True
    if isinstance(exc, socket.gaierror):
        return exc.errno == socket.EAI_AGAIN
    return type(exc) is OSError and exc.errno in _TRANSIENT_OS_ERRNOS


def _is_transient_psycopg_error(
    exc: psycopg.Error, *, invalidated: bool = False
) -> bool:
    if isinstance(exc, _PERMANENT_PSYCOPG):
        return False
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate is not None:
        return sqlstate in _TRANSIENT_SQLSTATES
    if isinstance(exc, _PSYCOPG_TIMEOUTS) or invalidated:
        return True
    return isinstance(exc, psycopg.OperationalError) and _is_transient_os_error(
        exc.__cause__
    )


def _is_transient_dbapi_error(exc: sa_exc.DBAPIError) -> bool:
    if isinstance(exc.orig, psycopg.Error):
        return _is_transient_psycopg_error(
            exc.orig, invalidated=exc.connection_invalidated
        )
    if isinstance(exc.orig, OSError):
        return _is_transient_os_error(exc.orig)
    return bool(exc.connection_invalidated)


def is_transient_storage_error(exc: BaseException) -> bool:
    if isinstance(exc, DeliveryLeaseVerificationError):
        return exc.transient
    if _is_transient_os_error(exc):
        return True
    if isinstance(exc, (sa_exc.DisconnectionError, sa_exc.TimeoutError)):
        return True
    if isinstance(exc, _PERMANENT_DB):
        return False
    if isinstance(exc, sa_exc.DBAPIError):
        return _is_transient_dbapi_error(exc)
    if isinstance(exc, psycopg.Error):
        return _is_transient_psycopg_error(exc, invalidated=False)
    return False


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
            "Delivery lease verification failed", transient=False
        )
        try:
            deadlines = await self.store.verify_active_attempt_lease(
                self.lease, request.attempt_id, now=self.clock()
            )
            fresh_now = v.utc(self.clock())
        except Exception as exc:
            self.failure = DeliveryLeaseVerificationError(
                "Delivery lease verification failed",
                transient=is_transient_storage_error(exc),
            )
            raise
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
        results: list[Result] = []
        for index, lease in enumerate(leases):
            try:
                result = await self._process_lease(lease)
            except BaseException as error:
                await self._cleanup(leases[index:], error)
                raise
            if result is not None:
                results.append(result)
        return tuple(results)

    async def _process_lease(self, lease: Lease) -> Result | None:
        try:
            result = await self._process(lease)
        except (
            ports.ConcurrentNotificationUpdateError,
            ports.NotificationJobNotFoundError,
        ):
            await self.store.release_lease(lease)
            return None
        dl.log_worker_result(result)
        if result.kind in (
            Kind.NOT_DUE_YET,
            Kind.ALREADY_TERMINAL,
            Kind.ALREADY_IN_PROGRESS,
        ):
            await self.store.release_lease(lease)
        return result

    async def _release_pending(
        self, pending: tuple[Lease, ...], error: BaseException
    ) -> None:
        for lease in pending:
            try:
                await self.store.release_lease(lease)
            except Exception:
                error.add_note(_CLEANUP_FAILED_NOTE)

    async def _cleanup(self, pending: tuple[Lease, ...], error: BaseException) -> None:
        if not pending:
            return
        task = asyncio.create_task(self._release_pending(pending, error))
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        if task.cancelled():
            error.add_note(_CLEANUP_FAILED_NOTE)
        else:
            task.exception()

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
