"""Tests for Notification runtime CLI entrypoint, supervision, and recovery."""

from __future__ import annotations

import asyncio
import errno
import io
import logging
import signal
import socket
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path
from typing import NoReturn, Protocol, TextIO, cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import exc as sa_exc

from notification import __main__ as cli
from notification import logging as ntf_logging
from notification.db import engine as db_engine
from notification.db.settings import LIBPQ_ENV_VARS
from notification.delivery.application import ports as del_ports
from notification.delivery.application import worker_outcomes as wo
from notification.delivery.application import worker_ports as wp
from notification.delivery.domain import values as v
from notification.delivery.domain.classification import TelegramFailure
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure.claims import (
    PostgresDeliveryClaimStore,
)
from notification.delivery.infrastructure.consumer_types import (
    ConsumerBackoffPolicy,
)
from notification.delivery.infrastructure.leases import DeliveryClaimLease as Lease
from notification.delivery.infrastructure.runner import (
    DeliveryLeaseVerificationError,
    PostgresDeliveryWorkerRunner,
    is_transient_storage_error,
)
from notification.delivery.infrastructure.uow import (
    PostgresNotificationDeliveryUnitOfWork,
)
from notification.rabbitmq.protocols import BrokerConnection
from notification.runtime import (
    NotificationDeliveryRuntime,
    NotificationRuntimeSettings,
)

InMemoryStore = run_path(str(Path(__file__).with_name("delivery") / "in_memory.py"))[
    "Store"
]


class _InMemoryStoreProtocol(Protocol):
    by_job_id: dict[v.NotificationJobId, Job]
    by_source_event_id: dict[v.SourceEventId, Job]

    def session(self) -> del_ports.NotificationDeliveryUnitOfWork: ...


NOW = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
BOT_TOKEN = "987654321:AbCdEfGhIjKlMnOpQrStUvWxYz-123456-"
SVC_TOKEN = "ntf-marketplace-service-token-xyz"
DB_PASS = "dbpass-secret-98765"
RMQ_PASS = "rmqpass-secret-54321"
DB_URL = f"postgresql+psycopg://notification_app:{DB_PASS}@127.0.0.1:5433/notification"
RMQ_URL = f"amqp://notification_consumer:{RMQ_PASS}@127.0.0.1:5672/marketplace_dev"
MP_URL = "http://127.0.0.1:8000"
TG_URL = "http://127.0.0.1:8081"
DEST = v.TelegramDestinationId(555000111)
APPROVED = v.NotificationCategory.LISTING_MODERATION_APPROVED
SECRETS = (BOT_TOKEN, SVC_TOKEN, DB_PASS, RMQ_PASS)
BASE_ENV = {
    "NOTIFICATION_DATABASE_URL": DB_URL,
    "NOTIFICATION_RABBITMQ_URL": RMQ_URL,
    "NOTIFICATION_MARKETPLACE_BASE_URL": MP_URL,
    "NOTIFICATION_MARKETPLACE_SERVICE_TOKEN": SVC_TOKEN,
    "TELEGRAM_BOT_TOKEN": BOT_TOKEN,
    "NOTIFICATION_TELEGRAM_API_BASE_URL": TG_URL,
}


def _seed_job(store: _InMemoryStoreProtocol, *, accepted_at: datetime = NOW) -> Job:
    intent = v.LogicalNotificationIntent(
        v.SourceEventId(uuid4()),
        APPROVED.value,
        APPROVED,
        v.RecipientUserId(uuid4()),
        v.TargetEntityId(uuid4()),
        1,
        accepted_at,
        f"corr-{uuid4().hex[:8]}",
    )
    job = Job(v.NotificationJobId(uuid4()), intent, accepted_at)
    store.by_job_id[job.job_id] = job
    store.by_source_event_id[job.intent.source_event_id] = job
    return job


class _InMemoryClaimStore(PostgresDeliveryClaimStore):
    """Test subclass faithfully preserving claims.py status != IN_PROGRESS semantics."""

    def __init__(self, store: _InMemoryStoreProtocol, events: list[str]) -> None:
        self._store = store
        self._events = events
        self.leases: dict[v.NotificationJobId, Lease] = {}
        self.release_calls: list[tuple[v.NotificationJobId, bool]] = []
        self._claim_versions: dict[v.NotificationJobId, int] = {}

    def leased_uow_factory(
        self,
        lease: Lease,
        *,
        clock: Callable[[], datetime],
        attempt_lease_duration: timedelta,
    ) -> Callable[[], PostgresNotificationDeliveryUnitOfWork]:
        del lease, clock, attempt_lease_duration
        return cast(
            Callable[[], PostgresNotificationDeliveryUnitOfWork], self._store.session
        )

    async def claim_due_jobs(
        self, *, worker_id: str, now: datetime, lease_duration: timedelta, limit: int
    ) -> tuple[Lease, ...]:
        claimed: list[Lease] = []
        for job in sorted(self._store.by_job_id.values(), key=lambda j: j.job_id.value):
            if len(claimed) >= limit:
                break
            if job.status not in {
                v.DeliveryOutcome.PENDING,
                v.DeliveryOutcome.RECOVERABLE_FAILURE,
                v.DeliveryOutcome.UNKNOWN,
            }:
                continue
            existing = self.leases.get(job.job_id)
            if existing is not None and existing.lease_expires_at > now:
                continue
            if job.next_attempt_at is not None and job.next_attempt_at > now:
                continue
            version = self._claim_versions.get(job.job_id, 0) + 1
            self._claim_versions[job.job_id] = version
            lease = Lease(job.job_id, worker_id, version, now + lease_duration)
            self.leases[job.job_id] = lease
            claimed.append(lease)
        return tuple(claimed)

    async def release_lease(self, lease: Lease) -> bool:
        job = self._store.by_job_id.get(lease.job_id)
        current = self.leases.get(lease.job_id)
        if (
            job is None
            or current != lease
            or job.status is v.DeliveryOutcome.IN_PROGRESS
        ):
            self.release_calls.append((lease.job_id, False))
            self._events.append(f"release_retained:{lease.job_id.value}")
            return False
        del self.leases[lease.job_id]
        self.release_calls.append((lease.job_id, True))
        self._events.append(f"release_done:{lease.job_id.value}")
        return True

    async def verify_active_attempt_lease(
        self, lease: Lease, attempt_id: v.DeliveryAttemptId, *, now: datetime
    ) -> tuple[datetime, datetime] | None:
        del attempt_id
        current = self.leases.get(lease.job_id)
        job = self._store.by_job_id.get(lease.job_id)
        if (
            current != lease
            or job is None
            or job.status is not v.DeliveryOutcome.IN_PROGRESS
            or current.lease_expires_at <= now
        ):
            return None
        return current.lease_expires_at, job.accepted_at + timedelta(hours=24)

    async def recover_interrupted_jobs(
        self, *, now: datetime, attempt_lease_duration: timedelta, limit: int
    ) -> tuple[wo.ProcessDeliveryResult, ...]:
        del attempt_lease_duration
        results: list[wo.ProcessDeliveryResult] = []
        for job_id, lease in list(self.leases.items()):
            if len(results) >= limit:
                break
            job = self._store.by_job_id.get(job_id)
            if (
                job is None
                or job.status is not v.DeliveryOutcome.IN_PROGRESS
                or lease.lease_expires_at > now
            ):
                continue
            del self.leases[job_id]
            active = job.attempts[-1]
            _, result = wo.settle_send_failure(
                job,
                active.attempt_id,
                TelegramFailure.INTERRUPTED.classify(),
                now,
                max(now, v.utc(job.updated_at)),
            )
            self._store.by_job_id[job_id] = result.job
            results.append(result)
        return tuple(results)


class _HarnessRuntime:
    """Fake runtime delegating worker batches to a real PostgresDeliveryWorkerRunner."""

    def __init__(
        self,
        *,
        runner: PostgresDeliveryWorkerRunner | None = None,
        events: list[str] | None = None,
        consumer_fn: Callable[[asyncio.Event], Awaitable[None]] | None = None,
        recover_fn: Callable[[int], Awaitable[tuple[wo.ProcessDeliveryResult, ...]]]
        | None = None,
        batch_fn: Callable[[int], Awaitable[tuple[wo.ProcessDeliveryResult, ...]]]
        | None = None,
        enter_error: Exception | None = None,
        dep_error: Exception | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self.runner = runner
        self.events = events if events is not None else []
        self._consumer_fn = consumer_fn
        self._recover_fn = recover_fn
        self._batch_fn = batch_fn
        self._enter_error = enter_error
        self._dep_error = dep_error
        self._close_error = close_error
        self.closed = False

    async def __aenter__(self) -> _HarnessRuntime:
        self.events.append("enter")
        if self._enter_error is not None:
            self.closed = True
            self.events.append("abort_close")
            raise self._enter_error
        return self

    async def __aexit__(self, exc_type: object, *_args: object) -> None:
        self.closed = True
        self.events.append("aclose")
        if self._close_error is not None and exc_type is None:
            raise self._close_error

    async def check_dependencies(self) -> None:
        self.events.append("check_dependencies")
        if self._dep_error is not None:
            raise self._dep_error

    async def run_consumer_until_stopped(self, *, stop_event: asyncio.Event) -> None:
        if self._consumer_fn is not None:
            await self._consumer_fn(stop_event)
            return
        try:
            await stop_event.wait()
        except asyncio.CancelledError:
            self.events.append("consumer_cancelled")
            raise
        self.events.append("consumer_stopped")

    async def recover_interrupted(
        self, *, limit: int = 20
    ) -> tuple[wo.ProcessDeliveryResult, ...]:
        if self._recover_fn is not None:
            return await self._recover_fn(limit)
        if self.runner is not None:
            return await self.runner.recover_interrupted(limit=limit)
        return ()

    async def run_delivery_batch(
        self, *, limit: int = 20
    ) -> tuple[wo.ProcessDeliveryResult, ...]:
        if self._batch_fn is not None:
            return await self._batch_fn(limit)
        if self.runner is not None:
            return await self.runner.run_batch(limit=limit)
        return ()


def _make_fake_rabbitmq_connect() -> Callable[..., Awaitable[BrokerConnection]]:
    queue = Mock()
    queue.get = AsyncMock(return_value=None)
    channel = Mock()
    channel.is_closed = False
    channel.get_queue = AsyncMock(return_value=queue)
    channel.close = AsyncMock()
    conn = Mock()
    conn.is_closed = False
    conn.channel = AsyncMock(return_value=channel)
    conn.close = AsyncMock()

    async def connect(_url: str, *, timeout: float) -> BrokerConnection:
        del timeout
        return cast(BrokerConnection, conn)

    return connect


def test_runtime_check_dependencies_and_run_consumer_until_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in LIBPQ_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    settings = NotificationRuntimeSettings.from_env(BASE_ENV)
    db_checks: list[object] = []
    http_calls: list[str] = []

    async def fake_db_check(engine: object) -> None:
        db_checks.append(engine)

    monkeypatch.setattr(
        db_engine, "check_notification_database_connection", fake_db_check
    )

    def fail_http(req: httpx.Request) -> httpx.Response:
        http_calls.append(str(req.url))
        raise AssertionError(f"Unexpected HTTP call during startup: {req.url}")

    async def run() -> None:
        async with NotificationDeliveryRuntime(
            settings,
            clock=lambda: NOW,
            revalidation_transport=httpx.MockTransport(fail_http),
            telegram_transport=httpx.MockTransport(fail_http),
            rabbitmq_connect_fn=_make_fake_rabbitmq_connect(),
            open_consumer_on_enter=True,
        ) as rt:
            await rt.check_dependencies()
            assert len(db_checks) == 1
            assert http_calls == []

            stop = asyncio.Event()
            stop.set()
            await rt.run_consumer_until_stopped(stop_event=stop)

            with pytest.raises(TypeError):
                await rt.run_consumer_until_stopped(
                    stop_event=cast(asyncio.Event, object())
                )

        with pytest.raises(RuntimeError):
            await rt.check_dependencies()
        with pytest.raises(RuntimeError):
            await rt.run_consumer_until_stopped(stop_event=asyncio.Event())

    asyncio.run(run())


@pytest.mark.parametrize(
    ("overrides", "expected_var"),
    [
        ({"NOTIFICATION_DATABASE_URL": None}, "NOTIFICATION_DATABASE_URL"),
        (
            {
                "NOTIFICATION_DATABASE_URL": (
                    f"postgresql+psycopg://notification_migrator:{DB_PASS}"
                    "@127.0.0.1:5433/notification"
                )
            },
            "NOTIFICATION_DATABASE_URL",
        ),
        (
            {
                "NOTIFICATION_DATABASE_URL": (
                    f"postgresql+psycopg://notification_app:{DB_PASS}"
                    "@127.0.0.1:5433/marketplace_test"
                )
            },
            "NOTIFICATION_DATABASE_URL",
        ),
        ({"PGHOST": "127.0.0.1"}, "PGHOST"),
        (
            {
                "NOTIFICATION_RABBITMQ_URL": (
                    f"amqp://marketplace_publisher:{RMQ_PASS}"
                    "@127.0.0.1:5672/marketplace_dev"
                )
            },
            "NOTIFICATION_RABBITMQ_URL",
        ),
        (
            {"NOTIFICATION_MARKETPLACE_BASE_URL": None},
            "NOTIFICATION_MARKETPLACE_BASE_URL",
        ),
        (
            {"NOTIFICATION_MARKETPLACE_SERVICE_TOKEN": None},
            "NOTIFICATION_MARKETPLACE_SERVICE_TOKEN",
        ),
        ({"TELEGRAM_BOT_TOKEN": None}, "TELEGRAM_BOT_TOKEN"),
        ({"TELEGRAM_BOT_TOKEN": SVC_TOKEN}, "TELEGRAM_BOT_TOKEN"),
        ({"NOTIFICATION_LOG_LEVEL": "VERBOSE"}, "NOTIFICATION_LOG_LEVEL"),
    ],
)
def test_main_invalid_env_prints_var_name_only_and_never_leaks_secrets(
    overrides: dict[str, str | None],
    expected_var: str,
) -> None:
    env = dict(BASE_ENV)
    for key, val in overrides.items():
        if val is None:
            env.pop(key, None)
        else:
            env[key] = val

    factory_called = False

    def fail_factory(*_args: object, **_kwargs: object) -> NoReturn:
        nonlocal factory_called
        factory_called = True
        raise AssertionError("runtime_factory must not run on invalid config")

    out_buf, err_buf = io.StringIO(), io.StringIO()
    rc = cli.main(
        environ=env,
        log_stream=out_buf,
        err_stream=err_buf,
        runtime_factory=fail_factory,
    )
    assert rc == 1
    assert factory_called is False
    assert out_buf.getvalue() == ""
    assert err_buf.getvalue() == f"{expected_var}\n"
    for secret in SECRETS:
        assert secret not in err_buf.getvalue()


@pytest.mark.parametrize("stage", ["enter", "dependencies"])
def test_main_startup_failure_closes_runtime_and_prints_fixed_token(
    stage: str,
) -> None:
    secret_exc = RuntimeError(
        f"auth failed db={DB_PASS} rmq={RMQ_PASS} bot={BOT_TOKEN} svc={SVC_TOKEN}"
    )
    events: list[str] = []
    rt = _HarnessRuntime(
        events=events,
        enter_error=secret_exc if stage == "enter" else None,
        dep_error=secret_exc if stage == "dependencies" else None,
    )
    out_buf, err_buf = io.StringIO(), io.StringIO()
    rc = cli.main(
        environ=BASE_ENV,
        log_stream=out_buf,
        err_stream=err_buf,
        runtime_factory=lambda _s, _stream: rt,
    )
    assert rc == 1
    assert rt.closed is True
    assert out_buf.getvalue() == ""
    assert err_buf.getvalue() == "NOTIFICATION_STARTUP_FAILED\n"
    for secret in SECRETS:
        assert secret not in err_buf.getvalue()


def test_shutdown_during_revalidation_releases_all_pending_leases_before_close() -> (
    None
):
    store = InMemoryStore()
    job_0, job_1 = sorted(
        [_seed_job(store), _seed_job(store)], key=lambda j: j.job_id.value
    )
    events: list[str] = []
    claim_store = _InMemoryClaimStore(store, events)
    reval_started = asyncio.Event()
    reval_calls: list[v.SourceEventId] = []

    class _BlockingRevalidator:
        async def revalidate(self, request: wp.RevalidationRequest) -> NoReturn:
            reval_calls.append(request.source_event_id)
            reval_started.set()
            await asyncio.Future()
            raise AssertionError("unreachable")

    runner = PostgresDeliveryWorkerRunner(
        store=claim_store,
        revalidator=_BlockingRevalidator(),
        transport=AsyncMock(),
        worker_id="notification-worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )
    rt = _HarnessRuntime(runner=runner, events=events)
    stop_event = asyncio.Event()
    out_buf, err_buf = io.StringIO(), io.StringIO()

    async def execute() -> int:
        task = asyncio.create_task(
            cli.run_notification_worker(
                rt,
                stop_event=stop_event,
                err_stream=err_buf,
                install_signals=False,
            )
        )
        await asyncio.wait_for(reval_started.wait(), timeout=2.0)
        stop_event.set()
        return await asyncio.wait_for(task, timeout=2.0)

    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)
    rc = asyncio.run(execute())

    assert rc == 0
    assert err_buf.getvalue() == ""
    assert len(reval_calls) == 1
    assert claim_store.leases == {}
    assert {jid for jid, released in claim_store.release_calls if released} == {
        job_0.job_id,
        job_1.job_id,
    }
    aclose_idx = events.index("aclose")
    assert events.index(f"release_done:{job_0.job_id.value}") < aclose_idx
    assert events.index(f"release_done:{job_1.job_id.value}") < aclose_idx
    assert any(
        events.index(tag) < aclose_idx
        for tag in ("consumer_cancelled", "consumer_stopped")
        if tag in events
    )


def test_shutdown_during_active_send_retains_in_progress_lease_for_recovery() -> None:
    store = InMemoryStore()
    job_0, job_1 = sorted(
        [_seed_job(store), _seed_job(store)], key=lambda j: j.job_id.value
    )
    events: list[str] = []
    now_box = [NOW]
    claim_store = _InMemoryClaimStore(store, events)
    send_started = asyncio.Event()
    reval_calls = 0

    class _ApprovingRevalidator:
        async def revalidate(
            self, request: wp.RevalidationRequest
        ) -> wp.RevalidationApproved:
            nonlocal reval_calls
            reval_calls += 1
            return wp.RevalidationApproved(
                source_event_id=request.source_event_id,
                recipient_user_id=request.recipient_user_id,
                target_entity_id=request.target_entity_id,
                content_version=request.content_version,
                destination_id=DEST,
                context=wp.ModerationContext(
                    category=APPROVED,
                    listing_title="Camera",
                    is_public_eligible=True,
                ),
            )

    class _BlockingTransport:
        async def send(self, request: wp.TelegramSendRequest) -> NoReturn:
            del request
            send_started.set()
            await asyncio.Future()
            raise AssertionError("unreachable")

    runner = PostgresDeliveryWorkerRunner(
        store=claim_store,
        revalidator=_ApprovingRevalidator(),
        transport=_BlockingTransport(),
        worker_id="notification-worker",
        clock=lambda: now_box[0],
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )
    rt = _HarnessRuntime(runner=runner, events=events)
    stop_event = asyncio.Event()
    out_buf, err_buf = io.StringIO(), io.StringIO()

    async def execute() -> tuple[int, tuple[wo.ProcessDeliveryResult, ...]]:
        task = asyncio.create_task(
            cli.run_notification_worker(
                rt,
                stop_event=stop_event,
                err_stream=err_buf,
                install_signals=False,
            )
        )
        await asyncio.wait_for(send_started.wait(), timeout=2.0)
        stop_event.set()
        code = await asyncio.wait_for(task, timeout=2.0)

        # Advance clock past attempt lease expiry and verify interrupted recovery.
        now_box[0] = NOW + timedelta(seconds=61)
        recovered = await runner.recover_interrupted(limit=20)
        return code, recovered

    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)
    rc, recovered = asyncio.run(execute())

    assert rc == 0
    assert err_buf.getvalue() == ""
    assert reval_calls == 1
    assert (job_0.job_id, False) in claim_store.release_calls
    assert (job_1.job_id, True) in claim_store.release_calls
    aclose_idx = events.index("aclose")
    assert events.index(f"release_retained:{job_0.job_id.value}") < aclose_idx
    assert events.index(f"release_done:{job_1.job_id.value}") < aclose_idx

    # Active IN_PROGRESS job recovered cleanly after lease expiry.
    assert len(recovered) == 1
    assert recovered[0].job.job_id == job_0.job_id
    assert recovered[0].kind is wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED
    assert recovered[0].attempt is not None
    assert recovered[0].attempt.outcome_code == "TELEGRAM_INTERRUPTED"
    assert store.by_job_id[job_1.job_id].status is v.DeliveryOutcome.PENDING


def _make_psycopg_with_cause(
    message: str, cause: BaseException
) -> psycopg.OperationalError:
    err = psycopg.OperationalError(message)
    err.__cause__ = cause
    return err


def _make_psycopg_with_context_only(
    message: str, context: BaseException
) -> psycopg.OperationalError:
    err = psycopg.OperationalError(message)
    err.__context__ = context
    return err


def test_interrupted_backoff_and_transient_storage_outages_retry_sanitized() -> None:
    transient_errors: list[Exception] = [
        ConnectionError(f"lost connection password={DB_PASS}"),
        TimeoutError("socket timed out"),
        BlockingIOError(errno.EAGAIN, "temporarily unavailable"),
        InterruptedError(errno.EINTR, "interrupted syscall"),
        socket.gaierror(socket.EAI_AGAIN, "temporary DNS failure"),
        OSError(errno.ECONNRESET, "reset by peer"),
        OSError(errno.ENETUNREACH, "network unreachable"),
        OSError(errno.EHOSTUNREACH, "host unreachable"),
        OSError(errno.ETIMEDOUT, "connection timed out"),
        sa_exc.OperationalError(
            "SELECT 1", {}, psycopg.errors.AdminShutdown("shutting down")
        ),
        sa_exc.OperationalError(
            "SELECT 1", {}, psycopg.errors.CannotConnectNow("starting up")
        ),
        sa_exc.OperationalError(
            "SELECT 1", {}, psycopg.errors.DeadlockDetected("deadlock")
        ),
        sa_exc.InternalError(
            "SELECT 1",
            {},
            psycopg.errors.IdleInTransactionSessionTimeout("idle tx timeout"),
        ),
        sa_exc.OperationalError(
            "SELECT 1", {}, psycopg.errors.ConnectionFailure("connection failure")
        ),
        psycopg.errors.ConnectionTimeout("connect timeout"),
        sa_exc.OperationalError(
            "SELECT 1",
            {},
            psycopg.errors.ConnectionTimeout("connect timeout"),
            connection_invalidated=False,
        ),
        psycopg.errors.CancellationTimeout("cancel timeout"),
        sa_exc.DisconnectionError("pool disconnected"),
        sa_exc.TimeoutError("pool timeout"),
        sa_exc.OperationalError(
            "SELECT 1",
            {},
            psycopg.OperationalError(f"conn drop {DB_PASS}"),
            connection_invalidated=True,
        ),
        sa_exc.InterfaceError(
            "SELECT 1",
            {},
            psycopg.InterfaceError("the connection is closed"),
            connection_invalidated=True,
        ),
        _make_psycopg_with_cause(
            f"socket drop {DB_PASS}", ConnectionResetError("peer reset")
        ),
        sa_exc.OperationalError(
            "SELECT 1",
            {},
            _make_psycopg_with_cause(
                f"wrapped drop {DB_PASS}", OSError(errno.ENETUNREACH, "net down")
            ),
            connection_invalidated=False,
        ),
        DeliveryLeaseVerificationError(
            "Delivery lease verification failed", transient=True
        ),
    ]
    call_idx = 0
    delays: list[float] = []
    entered_long_wait = asyncio.Event()
    events: list[str] = []

    idle_reached = False

    async def flaky_recover(_limit: int) -> tuple[wo.ProcessDeliveryResult, ...]:
        nonlocal call_idx, idle_reached
        if call_idx < len(transient_errors):
            err = transient_errors[call_idx]
            call_idx += 1
            raise err
        idle_reached = True
        return ()

    async def recording_sleep(delay: float, stop: asyncio.Event) -> None:
        delays.append(delay)
        if idle_reached:
            entered_long_wait.set()
            await cli.wait_or_stop(60.0, stop)

    rt = _HarnessRuntime(events=events, recover_fn=flaky_recover)
    stop_event = asyncio.Event()
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)

    async def execute() -> int:
        task = asyncio.create_task(
            cli.run_notification_worker(
                rt,
                stop_event=stop_event,
                backoff=ConsumerBackoffPolicy(
                    idle_poll_seconds=1.0,
                    initial_backoff_seconds=1.0,
                    max_backoff_seconds=8.0,
                ),
                sleep_fn=recording_sleep,
                err_stream=err_buf,
                install_signals=False,
            )
        )
        await asyncio.wait_for(entered_long_wait.wait(), timeout=2.0)
        stop_event.set()
        return await asyncio.wait_for(task, timeout=2.0)

    rc = asyncio.run(execute())

    assert rc == 0
    assert err_buf.getvalue() == ""
    expected_delays = [
        *[min(8.0, float(2**idx)) for idx in range(len(transient_errors))],
        1.0,
    ]
    assert delays == expected_delays
    lines = out_buf.getvalue().splitlines()
    assert len(lines) == len(transient_errors)
    for line in lines:
        assert " WARNING notification.runtime correlation_id=- " in line
        assert "outcome_code=TRANSIENT_STORAGE_FAILURE" in line
        assert "[redacted_log_message]" not in line
        assert DB_PASS not in line
        assert "deadlock" not in line


@pytest.mark.parametrize(
    "fatal_error",
    [
        PermissionError(errno.EACCES, f"permission denied {DB_PASS}"),
        FileNotFoundError(errno.ENOENT, "missing socket"),
        IsADirectoryError(errno.EISDIR, "is a directory"),
        OSError(errno.ENOSPC, "no space left"),
        OSError(errno.EROFS, "read-only filesystem"),
        OSError("ambiguous os error without errno"),
        socket.gaierror(socket.EAI_NONAME, "name or service not known"),
        ssl.SSLError("tls handshake failure"),
        psycopg.OperationalError(f"failed to resolve host {DB_PASS}"),
        _make_psycopg_with_context_only(
            "ambiguous with context only", ConnectionResetError("not cause")
        ),
        _make_psycopg_with_cause(
            "permission cause", PermissionError(errno.EACCES, "denied")
        ),
        sa_exc.OperationalError(
            None,
            None,
            psycopg.OperationalError(f"failed to resolve host {DB_PASS}"),
            connection_invalidated=False,
        ),
        sa_exc.OperationalError(
            "SELECT 1",
            {},
            psycopg.OperationalError("ambiguous connection failure"),
            connection_invalidated=False,
        ),
        sa_exc.OperationalError(
            "SELECT 1",
            {},
            RuntimeError("non-psycopg error"),
            connection_invalidated=False,
        ),
        sa_exc.OperationalError(
            "SELECT 1",
            {},
            PermissionError(errno.EACCES, "denied"),
            connection_invalidated=True,
        ),
        sa_exc.ProgrammingError(
            "SELECT * FROM missing",
            {},
            psycopg.errors.UndefinedTable("missing table"),
        ),
        sa_exc.ProgrammingError(
            "SELECT 1",
            {},
            psycopg.errors.InsufficientPrivilege("permission denied"),
            connection_invalidated=True,
        ),
        sa_exc.OperationalError(
            "SELECT 1",
            {},
            psycopg.errors.InvalidPassword(f"password auth failed {DB_PASS}"),
            connection_invalidated=True,
        ),
        sa_exc.OperationalError(
            "SELECT 1",
            {},
            psycopg.errors.DatabaseDropped("database dropped"),
            connection_invalidated=True,
        ),
        sa_exc.IntegrityError(
            "INSERT", {}, psycopg.errors.CheckViolation("check failed")
        ),
        sa_exc.DataError(
            "SELECT", {}, psycopg.errors.InvalidTextRepresentation("bad uuid")
        ),
        sa_exc.InterfaceError(
            "SELECT",
            {},
            psycopg.InterfaceError("invalid parameter"),
            connection_invalidated=False,
        ),
        sa_exc.InternalError(
            "SELECT",
            {},
            psycopg.errors.InFailedSqlTransaction("aborted transaction"),
        ),
        sa_exc.InvalidRequestError("bad session state"),
        psycopg.errors.InvalidPassword(f"direct auth failed {DB_PASS}"),
        psycopg.errors.UndefinedTable("direct missing table"),
        DeliveryLeaseVerificationError("Delivery lease verification failed"),
        DeliveryLeaseVerificationError(
            "Delivery lease verification failed", transient=False
        ),
        RuntimeError(f"unexpected worker bug secret={SVC_TOKEN}"),
    ],
)
def test_permanent_storage_or_worker_errors_fail_closed_and_stop_sibling(
    fatal_error: Exception,
) -> None:
    events: list[str] = []
    consumer_started = asyncio.Event()
    sleep_calls = 0

    async def wait_consumer(stop: asyncio.Event) -> None:
        consumer_started.set()
        try:
            await stop.wait()
        except asyncio.CancelledError:
            events.append("consumer_cancelled")
            raise
        events.append("consumer_stopped")

    async def fail_recover(_limit: int) -> tuple[wo.ProcessDeliveryResult, ...]:
        await consumer_started.wait()
        raise fatal_error

    async def no_sleep(_delay: float, _stop: asyncio.Event) -> None:
        nonlocal sleep_calls
        sleep_calls += 1

    rt = _HarnessRuntime(
        events=events, consumer_fn=wait_consumer, recover_fn=fail_recover
    )
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)

    rc = asyncio.run(
        cli.run_notification_worker(
            rt,
            sleep_fn=no_sleep,
            err_stream=err_buf,
            install_signals=False,
        )
    )

    assert rc == 1
    assert sleep_calls == 0
    assert rt.closed is True
    assert err_buf.getvalue() == "NOTIFICATION_RUNTIME_FAILED\n"
    log_out = out_buf.getvalue()
    assert "ERROR notification.runtime correlation_id=-" in log_out
    assert "outcome_code=NOTIFICATION_RUNTIME_FAILED" in log_out
    assert "TRANSIENT_STORAGE_FAILURE" not in log_out
    for secret in SECRETS:
        assert secret not in log_out
        assert secret not in err_buf.getvalue()
    aclose_idx = events.index("aclose")
    assert any(
        events.index(tag) < aclose_idx
        for tag in ("consumer_cancelled", "consumer_stopped")
        if tag in events
    )


def test_fatal_consumer_error_cancels_active_worker_and_preserves_in_progress_lease() -> (
    None
):
    store = InMemoryStore()
    job_0, job_1 = sorted(
        [_seed_job(store), _seed_job(store)], key=lambda j: j.job_id.value
    )
    events: list[str] = []
    claim_store = _InMemoryClaimStore(store, events)
    send_started = asyncio.Event()

    class _ApprovingRevalidator:
        async def revalidate(
            self, request: wp.RevalidationRequest
        ) -> wp.RevalidationApproved:
            return wp.RevalidationApproved(
                source_event_id=request.source_event_id,
                recipient_user_id=request.recipient_user_id,
                target_entity_id=request.target_entity_id,
                content_version=request.content_version,
                destination_id=DEST,
                context=wp.ModerationContext(
                    category=APPROVED,
                    listing_title="Drill",
                    is_public_eligible=True,
                ),
            )

    class _BlockingTransport:
        async def send(self, request: wp.TelegramSendRequest) -> NoReturn:
            del request
            send_started.set()
            await asyncio.Future()
            raise AssertionError("unreachable")

    async def crashing_consumer(_stop: asyncio.Event) -> None:
        await send_started.wait()
        raise RuntimeError(f"consumer crash rmq={RMQ_PASS}")

    runner = PostgresDeliveryWorkerRunner(
        store=claim_store,
        revalidator=_ApprovingRevalidator(),
        transport=_BlockingTransport(),
        worker_id="notification-worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )
    rt = _HarnessRuntime(runner=runner, events=events, consumer_fn=crashing_consumer)
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)

    rc = asyncio.run(
        cli.run_notification_worker(rt, err_stream=err_buf, install_signals=False)
    )

    assert rc == 1
    assert rt.closed is True
    assert err_buf.getvalue() == "NOTIFICATION_RUNTIME_FAILED\n"
    assert RMQ_PASS not in out_buf.getvalue()
    assert RMQ_PASS not in err_buf.getvalue()
    assert "outcome_code=NOTIFICATION_RUNTIME_FAILED" in out_buf.getvalue()
    assert (job_0.job_id, False) in claim_store.release_calls
    assert (job_1.job_id, True) in claim_store.release_calls
    aclose_idx = events.index("aclose")
    assert events.index(f"release_retained:{job_0.job_id.value}") < aclose_idx
    assert events.index(f"release_done:{job_1.job_id.value}") < aclose_idx


def test_premature_consumer_exit_fails_closed_and_cancels_worker() -> None:
    events: list[str] = []
    worker_started = asyncio.Event()

    async def premature_consumer(_stop: asyncio.Event) -> None:
        await worker_started.wait()
        return None

    async def wait_worker(_limit: int) -> tuple[wo.ProcessDeliveryResult, ...]:
        worker_started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            events.append("worker_cancelled")
            raise
        return ()

    rt = _HarnessRuntime(
        events=events, consumer_fn=premature_consumer, recover_fn=wait_worker
    )
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)

    rc = asyncio.run(
        cli.run_notification_worker(rt, err_stream=err_buf, install_signals=False)
    )

    assert rc == 1
    assert err_buf.getvalue() == "NOTIFICATION_RUNTIME_FAILED\n"
    assert events.index("worker_cancelled") < events.index("aclose")


def test_outer_cancellation_cleans_up_tasks_before_runtime_close() -> None:
    events: list[str] = []
    both_started = asyncio.Event()
    started_count = 0

    async def mark_and_block(tag: str) -> None:
        nonlocal started_count
        started_count += 1
        if started_count == 2:
            both_started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            events.append(tag)
            raise

    async def consumer(_stop: asyncio.Event) -> None:
        await mark_and_block("consumer_cancelled")

    async def worker(_limit: int) -> tuple[wo.ProcessDeliveryResult, ...]:
        await mark_and_block("worker_cancelled")
        return ()

    rt = _HarnessRuntime(events=events, consumer_fn=consumer, recover_fn=worker)
    err_buf = io.StringIO()

    async def execute() -> None:
        task = asyncio.create_task(
            cli.run_notification_worker(rt, err_stream=err_buf, install_signals=False)
        )
        await asyncio.wait_for(both_started.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(execute())
    assert rt.closed is True
    assert err_buf.getvalue() == ""
    aclose_idx = events.index("aclose")
    assert events.index("consumer_cancelled") < aclose_idx
    assert events.index("worker_cancelled") < aclose_idx


def test_main_routes_operational_logs_separately_from_fatal_stderr_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in LIBPQ_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    async def fake_db_check(_engine: object) -> None:
        return None

    monkeypatch.setattr(
        db_engine, "check_notification_database_connection", fake_db_check
    )

    out_buf, err_buf = io.StringIO(), io.StringIO()

    def build_runtime(
        settings: NotificationRuntimeSettings, stream: TextIO
    ) -> NotificationDeliveryRuntime:
        rt = NotificationDeliveryRuntime(
            settings,
            clock=lambda: NOW,
            revalidation_transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={})
            ),
            telegram_transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={})
            ),
            rabbitmq_connect_fn=_make_fake_rabbitmq_connect(),
            open_consumer_on_enter=True,
            configure_logging=True,
            log_stream=stream,
        )

        async def emit_and_fail(
            *, limit: int = 20
        ) -> tuple[wo.ProcessDeliveryResult, ...]:
            del limit
            ntf_logging.log_delivery_event(
                ntf_logging.NotificationLogEvent.LOGICAL_ACCEPTED,
                correlation_id="corr-stream-sep",
                category=APPROVED,
            )
            raise RuntimeError(f"fatal boom token={BOT_TOKEN}")

        monkeypatch.setattr(rt, "recover_interrupted", emit_and_fail)
        return rt

    rc = cli.main(
        environ=BASE_ENV,
        log_stream=out_buf,
        err_stream=err_buf,
        runtime_factory=build_runtime,
    )

    assert rc == 1
    assert err_buf.getvalue() == "NOTIFICATION_RUNTIME_FAILED\n"
    stdout_text = out_buf.getvalue()
    assert "notification.delivery.logical_accepted" in stdout_text
    assert "correlation_id=corr-stream-sep" in stdout_text
    assert "notification.runtime" in stdout_text
    assert "outcome_code=NOTIFICATION_RUNTIME_FAILED" in stdout_text
    assert BOT_TOKEN not in stdout_text
    assert BOT_TOKEN not in err_buf.getvalue()


def test_sigterm_signal_handler_drives_clean_exit_zero() -> None:
    events: list[str] = []
    ready = asyncio.Event()

    async def wait_consumer(stop: asyncio.Event) -> None:
        ready.set()
        try:
            await stop.wait()
        except asyncio.CancelledError:
            events.append("consumer_cancelled")
            raise
        events.append("consumer_stopped")

    rt = _HarnessRuntime(events=events, consumer_fn=wait_consumer)
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)

    async def execute() -> int:
        task = asyncio.create_task(
            cli.run_notification_worker(rt, err_stream=err_buf, install_signals=True)
        )
        await asyncio.wait_for(ready.wait(), timeout=2.0)
        signal.raise_signal(signal.SIGTERM)
        return await asyncio.wait_for(task, timeout=2.0)

    rc = asyncio.run(execute())
    assert rc == 0
    assert rt.closed is True
    assert err_buf.getvalue() == ""


def test_aclose_failure_on_shutdown_prints_runtime_failed() -> None:
    stop = asyncio.Event()
    stop.set()
    rt = _HarnessRuntime(close_error=RuntimeError(f"close fail {DB_PASS}"))
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)

    rc = asyncio.run(
        cli.run_notification_worker(
            rt, stop_event=stop, err_stream=err_buf, install_signals=False
        )
    )
    assert rc == 1
    assert err_buf.getvalue() == "NOTIFICATION_RUNTIME_FAILED\n"
    assert "outcome_code=NOTIFICATION_RUNTIME_FAILED" in out_buf.getvalue()
    assert DB_PASS not in out_buf.getvalue()
    assert DB_PASS not in err_buf.getvalue()


class _StaticApprovingRevalidator:
    async def revalidate(
        self, request: wp.RevalidationRequest
    ) -> wp.RevalidationApproved:
        return wp.RevalidationApproved(
            source_event_id=request.source_event_id,
            recipient_user_id=request.recipient_user_id,
            target_entity_id=request.target_entity_id,
            content_version=request.content_version,
            destination_id=DEST,
            context=wp.ModerationContext(
                category=APPROVED,
                listing_title="Tripod",
                is_public_eligible=True,
            ),
        )


def test_delivery_lease_verification_error_strict_bool_contract() -> None:
    default_err = DeliveryLeaseVerificationError()
    assert str(default_err) == "Delivery lease verification failed"
    assert default_err.transient is False
    assert is_transient_storage_error(default_err) is False

    transient_err = DeliveryLeaseVerificationError(transient=True)
    assert transient_err.transient is True
    assert is_transient_storage_error(transient_err) is True

    for invalid in (0, 1, "true", None):
        with pytest.raises(TypeError):
            DeliveryLeaseVerificationError(transient=cast(bool, invalid))

    for transient_os in (
        OSError(errno.EAGAIN, "again"),
        OSError(errno.EWOULDBLOCK, "wouldblock"),
        OSError(errno.EINTR, "intr"),
        OSError(errno.EPIPE, "pipe"),
        OSError(errno.ECONNABORTED, "aborted"),
        OSError(errno.ECONNREFUSED, "refused"),
        OSError(errno.ENETDOWN, "netdown"),
        OSError(errno.ENETRESET, "netreset"),
        OSError(errno.EHOSTDOWN, "hostdown"),
    ):
        assert is_transient_storage_error(transient_os) is True

    for permanent_os in (
        NotADirectoryError(errno.ENOTDIR, "not dir"),
        FileExistsError(errno.EEXIST, "exists"),
        ChildProcessError(errno.ECHILD, "no child"),
        ProcessLookupError(errno.ESRCH, "no proc"),
        socket.gaierror(socket.EAI_FAIL, "dns fail"),
        socket.gaierror(None, "dns none"),
        OSError(errno.EINVAL, "invalid"),
        OSError(errno.EBADF, "bad fd"),
        PermissionError(errno.EAGAIN, "subclass must fail closed"),
    ):
        assert is_transient_storage_error(permanent_os) is False

    # Finished libpq connection failure (sqlstate=None, invalidated=False) fails closed.
    bad_conn = psycopg.OperationalError("connection failed: password auth failed")
    assert bad_conn.sqlstate is None
    assert is_transient_storage_error(bad_conn) is False
    assert (
        is_transient_storage_error(
            sa_exc.OperationalError(None, None, bad_conn, connection_invalidated=False)
        )
        is False
    )


@pytest.mark.parametrize(
    "verify_error",
    [
        psycopg.errors.InsufficientPrivilege(f"permission denied {DB_PASS}"),
        sa_exc.ProgrammingError(
            "SELECT 1",
            {},
            psycopg.errors.InsufficientPrivilege(f"permission denied {DB_PASS}"),
        ),
        psycopg.errors.InvalidPassword(f"password auth failed {DB_PASS}"),
        PermissionError(errno.EACCES, f"socket permission denied {DB_PASS}"),
        psycopg.OperationalError(f"failed to resolve host {DB_PASS}"),
        sa_exc.OperationalError(
            None,
            None,
            psycopg.OperationalError(f"connection failed {DB_PASS}"),
            connection_invalidated=False,
        ),
    ],
)
def test_real_runner_lease_verification_permanent_failures_fail_closed(
    verify_error: Exception,
) -> None:
    # 1. Direct runner check: sanitized DeliveryLeaseVerificationError(transient=False).
    direct_store = InMemoryStore()
    d0, d1 = sorted(
        [_seed_job(direct_store), _seed_job(direct_store)], key=lambda j: j.job_id.value
    )
    direct_events: list[str] = []
    direct_claims = _InMemoryClaimStore(direct_store, direct_events)

    async def fail_verify(
        lease: Lease, attempt_id: v.DeliveryAttemptId, *, now: datetime
    ) -> tuple[datetime, datetime] | None:
        del lease, attempt_id, now
        raise verify_error

    direct_claims.verify_active_attempt_lease = fail_verify  # type: ignore[method-assign]
    direct_transport = AsyncMock()
    direct_runner = PostgresDeliveryWorkerRunner(
        store=direct_claims,
        revalidator=_StaticApprovingRevalidator(),
        transport=direct_transport,
        worker_id="notification-worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )

    with pytest.raises(
        DeliveryLeaseVerificationError, match="^Delivery lease verification failed$"
    ) as caught:
        asyncio.run(direct_runner.run_batch(limit=2))
    assert caught.value.transient is False
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert direct_transport.send.await_count == 0
    assert (d0.job_id, False) in direct_claims.release_calls
    assert (d1.job_id, True) in direct_claims.release_calls

    # 2. Full supervised worker check: fatal exit 1, 0 sleeps, sibling cancelled.
    store = InMemoryStore()
    job_0, job_1 = sorted(
        [_seed_job(store), _seed_job(store)], key=lambda j: j.job_id.value
    )
    events: list[str] = []
    claim_store = _InMemoryClaimStore(store, events)
    claim_store.verify_active_attempt_lease = fail_verify  # type: ignore[method-assign]
    transport = AsyncMock()
    consumer_started = asyncio.Event()
    sleep_calls = 0

    async def wait_consumer(stop: asyncio.Event) -> None:
        consumer_started.set()
        try:
            await stop.wait()
        except asyncio.CancelledError:
            events.append("consumer_cancelled")
            raise
        events.append("consumer_stopped")

    async def no_sleep(_delay: float, _stop: asyncio.Event) -> None:
        nonlocal sleep_calls
        sleep_calls += 1

    runner = PostgresDeliveryWorkerRunner(
        store=claim_store,
        revalidator=_StaticApprovingRevalidator(),
        transport=transport,
        worker_id="notification-worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )
    rt = _HarnessRuntime(
        runner=runner,
        events=events,
        consumer_fn=wait_consumer,
        recover_fn=lambda _limit: _await_then_empty(consumer_started),
    )
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)

    rc = asyncio.run(
        cli.run_notification_worker(
            rt, sleep_fn=no_sleep, err_stream=err_buf, install_signals=False
        )
    )

    assert rc == 1
    assert sleep_calls == 0
    assert transport.send.await_count == 0
    assert err_buf.getvalue() == "NOTIFICATION_RUNTIME_FAILED\n"
    assert "outcome_code=NOTIFICATION_RUNTIME_FAILED" in out_buf.getvalue()
    assert "TRANSIENT_STORAGE_FAILURE" not in out_buf.getvalue()
    for secret in SECRETS:
        assert secret not in out_buf.getvalue()
        assert secret not in err_buf.getvalue()
    aclose_idx = events.index("aclose")
    assert events.index(f"release_retained:{job_0.job_id.value}") < aclose_idx
    assert events.index(f"release_done:{job_1.job_id.value}") < aclose_idx
    assert any(
        events.index(tag) < aclose_idx
        for tag in ("consumer_cancelled", "consumer_stopped")
        if tag in events
    )


async def _await_then_empty(
    flag: asyncio.Event,
) -> tuple[wo.ProcessDeliveryResult, ...]:
    await flag.wait()
    return ()


@pytest.mark.parametrize(
    "verify_error",
    [
        sa_exc.OperationalError(
            "SELECT 1", {}, psycopg.errors.DeadlockDetected("deadlock")
        ),
        sa_exc.DisconnectionError("pool disconnected"),
        ConnectionResetError("peer reset"),
        OSError(errno.ENETUNREACH, "network unreachable"),
        psycopg.errors.ConnectionTimeout("connect timeout"),
        sa_exc.OperationalError(
            "SELECT 1",
            {},
            psycopg.OperationalError(f"conn dropped {DB_PASS}"),
            connection_invalidated=True,
        ),
        _make_psycopg_with_cause(
            f"socket dropped {DB_PASS}", ConnectionResetError("reset")
        ),
    ],
)
def test_real_runner_lease_verification_transient_failures_retry_sanitized(
    verify_error: Exception,
) -> None:
    store = InMemoryStore()
    job_0, job_1 = sorted(
        [_seed_job(store), _seed_job(store)], key=lambda j: j.job_id.value
    )
    events: list[str] = []
    claim_store = _InMemoryClaimStore(store, events)
    direct_called = False

    async def fail_verify(
        lease: Lease, attempt_id: v.DeliveryAttemptId, *, now: datetime
    ) -> tuple[datetime, datetime] | None:
        nonlocal direct_called
        del lease, attempt_id, now
        direct_called = True
        raise verify_error

    claim_store.verify_active_attempt_lease = fail_verify  # type: ignore[method-assign]
    transport = AsyncMock()
    runner = PostgresDeliveryWorkerRunner(
        store=claim_store,
        revalidator=_StaticApprovingRevalidator(),
        transport=transport,
        worker_id="notification-worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )

    # 1. Direct runner check: sanitized DeliveryLeaseVerificationError(transient=True).
    with pytest.raises(
        DeliveryLeaseVerificationError, match="^Delivery lease verification failed$"
    ) as caught:
        asyncio.run(runner.run_batch(limit=2))
    assert direct_called is True
    assert caught.value.transient is True
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert transport.send.await_count == 0
    assert (job_0.job_id, False) in claim_store.release_calls
    assert (job_1.job_id, True) in claim_store.release_calls

    # 2. Supervised loop retries cleanly with backoff and exits 0 on stop_event.
    store_2 = InMemoryStore()
    _seed_job(store_2)
    _seed_job(store_2)
    events_2: list[str] = []
    claims_2 = _InMemoryClaimStore(store_2, events_2)
    claims_2.verify_active_attempt_lease = fail_verify  # type: ignore[method-assign]
    transport_2 = AsyncMock()
    runner_2 = PostgresDeliveryWorkerRunner(
        store=claims_2,
        revalidator=_StaticApprovingRevalidator(),
        transport=transport_2,
        worker_id="notification-worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )
    backoff_reached = asyncio.Event()
    delays: list[float] = []

    async def recording_sleep(delay: float, stop: asyncio.Event) -> None:
        delays.append(delay)
        backoff_reached.set()
        await cli.wait_or_stop(60.0, stop)

    rt = _HarnessRuntime(runner=runner_2, events=events_2)
    stop_event = asyncio.Event()
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)

    async def execute() -> int:
        task = asyncio.create_task(
            cli.run_notification_worker(
                rt,
                stop_event=stop_event,
                sleep_fn=recording_sleep,
                err_stream=err_buf,
                install_signals=False,
            )
        )
        await asyncio.wait_for(backoff_reached.wait(), timeout=2.0)
        stop_event.set()
        return await asyncio.wait_for(task, timeout=2.0)

    rc = asyncio.run(execute())

    assert rc == 0
    assert transport_2.send.await_count == 0
    assert delays == [1.0]
    assert err_buf.getvalue() == ""
    assert "outcome_code=TRANSIENT_STORAGE_FAILURE" in out_buf.getvalue()
    assert DB_PASS not in out_buf.getvalue()
    assert "consumer_stopped" in events_2 or "consumer_cancelled" in events_2


class _FailingEnterUnit:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def __aenter__(self) -> NoReturn:
        raise self._error

    async def __aexit__(self, *_args: object) -> None:
        return None


def _make_failing_uow_factory(
    error: Exception,
) -> Callable[
    ...,
    Callable[[], PostgresNotificationDeliveryUnitOfWork],
]:
    def factory(
        lease: Lease,
        *,
        clock: Callable[[], datetime],
        attempt_lease_duration: timedelta,
    ) -> Callable[[], PostgresNotificationDeliveryUnitOfWork]:
        del lease, clock, attempt_lease_duration
        return lambda: cast(
            PostgresNotificationDeliveryUnitOfWork, _FailingEnterUnit(error)
        )

    return factory


def test_real_runner_fatal_pending_stage_error_releases_all_pending_leases_before_close() -> (
    None
):
    store = InMemoryStore()
    job_0, job_1 = sorted(
        [_seed_job(store), _seed_job(store)], key=lambda j: j.job_id.value
    )
    events: list[str] = []
    claim_store = _InMemoryClaimStore(store, events)
    transport = AsyncMock()
    fatal = sa_exc.ProgrammingError(
        "SELECT * FROM notification.delivery_jobs",
        {},
        psycopg.errors.UndefinedTable(f"missing table {DB_PASS}"),
    )
    claim_store.leased_uow_factory = _make_failing_uow_factory(fatal)  # type: ignore[method-assign]
    runner = PostgresDeliveryWorkerRunner(
        store=claim_store,
        revalidator=_StaticApprovingRevalidator(),
        transport=transport,
        worker_id="notification-worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )
    rt = _HarnessRuntime(runner=runner, events=events)
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)

    rc = asyncio.run(
        cli.run_notification_worker(rt, err_stream=err_buf, install_signals=False)
    )

    assert rc == 1
    assert transport.send.await_count == 0
    assert claim_store.leases == {}
    assert {jid for jid, released in claim_store.release_calls if released} == {
        job_0.job_id,
        job_1.job_id,
    }
    assert err_buf.getvalue() == "NOTIFICATION_RUNTIME_FAILED\n"
    assert "outcome_code=NOTIFICATION_RUNTIME_FAILED" in out_buf.getvalue()
    assert DB_PASS not in out_buf.getvalue()
    aclose_idx = events.index("aclose")
    assert events.index(f"release_done:{job_0.job_id.value}") < aclose_idx
    assert events.index(f"release_done:{job_1.job_id.value}") < aclose_idx
    assert any(
        events.index(tag) < aclose_idx
        for tag in ("consumer_cancelled", "consumer_stopped")
        if tag in events
    )


def test_real_runner_fatal_post_in_progress_error_retains_active_and_releases_pending() -> (
    None
):
    store = InMemoryStore()
    job_0, job_1 = sorted(
        [_seed_job(store), _seed_job(store)], key=lambda j: j.job_id.value
    )
    events: list[str] = []
    now_box = [NOW]
    claim_store = _InMemoryClaimStore(store, events)
    uow_opens = 0
    fatal = sa_exc.ProgrammingError(
        "UPDATE notification.delivery_jobs",
        {},
        psycopg.errors.InsufficientPrivilege(f"denied {DB_PASS}"),
    )

    class _FailingThirdUow:
        async def __aenter__(self) -> NoReturn:
            raise fatal

        async def __aexit__(self, *_args: object) -> None:
            return None

    def failing_factory(
        lease: Lease,
        *,
        clock: Callable[[], datetime],
        attempt_lease_duration: timedelta,
    ) -> Callable[[], PostgresNotificationDeliveryUnitOfWork]:
        del lease, clock, attempt_lease_duration

        def open_unit() -> PostgresNotificationDeliveryUnitOfWork:
            nonlocal uow_opens
            uow_opens += 1
            if uow_opens == 3:
                return cast(PostgresNotificationDeliveryUnitOfWork, _FailingThirdUow())
            return cast(PostgresNotificationDeliveryUnitOfWork, store.session())

        return open_unit

    claim_store.leased_uow_factory = failing_factory  # type: ignore[method-assign]
    transport = AsyncMock()
    transport.send.return_value = wp.TelegramSendAccepted(v.TelegramMessageId(777), NOW)
    runner = PostgresDeliveryWorkerRunner(
        store=claim_store,
        revalidator=_StaticApprovingRevalidator(),
        transport=transport,
        worker_id="notification-worker",
        clock=lambda: now_box[0],
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )
    rt = _HarnessRuntime(runner=runner, events=events)
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)

    rc = asyncio.run(
        cli.run_notification_worker(rt, err_stream=err_buf, install_signals=False)
    )

    assert rc == 1
    assert transport.send.await_count == 1
    assert err_buf.getvalue() == "NOTIFICATION_RUNTIME_FAILED\n"
    assert (job_0.job_id, False) in claim_store.release_calls
    assert (job_1.job_id, True) in claim_store.release_calls
    aclose_idx = events.index("aclose")
    assert events.index(f"release_retained:{job_0.job_id.value}") < aclose_idx
    assert events.index(f"release_done:{job_1.job_id.value}") < aclose_idx

    now_box[0] = NOW + timedelta(seconds=61)
    recovered = asyncio.run(runner.recover_interrupted(limit=20))
    assert len(recovered) == 1
    assert recovered[0].job.job_id == job_0.job_id
    assert recovered[0].attempt is not None
    assert recovered[0].attempt.outcome_code == "TELEGRAM_INTERRUPTED"
    assert store.by_job_id[job_1.job_id].status is v.DeliveryOutcome.PENDING


def _install_worker_shield_tracker(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    cancelled = asyncio.Event()
    orig_shield = asyncio.shield

    def tracking_shield(aw: object) -> asyncio.Future[object]:
        fut = orig_shield(cast(Awaitable[object], aw))
        current = asyncio.current_task()
        if current is not None and current.get_name() == "notification-worker":

            def _on_done(done_fut: asyncio.Future[object]) -> None:
                if done_fut.cancelled():
                    cancelled.set()

            fut.add_done_callback(_on_done)
        return fut

    monkeypatch.setattr(asyncio, "shield", tracking_shield)
    return cancelled


def _inject_fatal_stage(claim_store: _InMemoryClaimStore, stage: str) -> None:
    if stage == "pending_programming_error":
        fatal = sa_exc.ProgrammingError(
            "SELECT 1", {}, psycopg.errors.UndefinedTable(f"missing {DB_PASS}")
        )
        claim_store.leased_uow_factory = _make_failing_uow_factory(fatal)  # type: ignore[method-assign]
        return

    async def fail_verify(
        lease: Lease, attempt_id: v.DeliveryAttemptId, *, now: datetime
    ) -> tuple[datetime, datetime] | None:
        del lease, attempt_id, now
        raise psycopg.errors.InsufficientPrivilege(f"denied {DB_PASS}")

    claim_store.verify_active_attempt_lease = fail_verify  # type: ignore[method-assign]


@pytest.mark.parametrize("trigger", ["stop_event", "outer_cancel"])
@pytest.mark.parametrize(
    "stage", ["pending_programming_error", "in_progress_verify_permanent"]
)
def test_real_runner_fatal_cleanup_survives_concurrent_shutdown_and_outer_cancel(
    monkeypatch: pytest.MonkeyPatch,
    trigger: str,
    stage: str,
) -> None:
    store = InMemoryStore()
    job_0, job_1, job_2 = sorted(
        [_seed_job(store), _seed_job(store), _seed_job(store)],
        key=lambda j: j.job_id.value,
    )
    events: list[str] = []
    claim_store = _InMemoryClaimStore(store, events)
    release_entered = asyncio.Event()
    release_unblock = asyncio.Event()
    worker_cleanup_shield_cancelled = _install_worker_shield_tracker(monkeypatch)
    orig_release = claim_store.release_lease

    async def pausing_release(lease: Lease) -> bool:
        if lease.job_id == job_0.job_id:
            release_entered.set()
            await release_unblock.wait()
        return await orig_release(lease)

    claim_store.release_lease = pausing_release  # type: ignore[method-assign]
    _inject_fatal_stage(claim_store, stage)

    transport = AsyncMock()
    runner = PostgresDeliveryWorkerRunner(
        store=claim_store,
        revalidator=_StaticApprovingRevalidator(),
        transport=transport,
        worker_id="notification-worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )
    rt = _HarnessRuntime(runner=runner, events=events)
    stop_event = asyncio.Event()
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)

    async def execute() -> int:
        task = asyncio.create_task(
            cli.run_notification_worker(
                rt,
                stop_event=stop_event,
                err_stream=err_buf,
                install_signals=False,
            )
        )
        await asyncio.wait_for(release_entered.wait(), timeout=2.0)
        if trigger == "stop_event":
            stop_event.set()
        else:
            task.cancel()
        # Explicitly synchronize on worker cancellation before unblocking first release.
        await asyncio.wait_for(worker_cleanup_shield_cancelled.wait(), timeout=2.0)
        assert claim_store.release_calls == []
        release_unblock.set()
        return await asyncio.wait_for(task, timeout=2.0)

    rc = asyncio.run(execute())

    assert rc == 1
    assert transport.send.await_count == 0
    assert err_buf.getvalue() == "NOTIFICATION_RUNTIME_FAILED\n"
    assert "outcome_code=NOTIFICATION_RUNTIME_FAILED" in out_buf.getvalue()
    assert DB_PASS not in out_buf.getvalue()
    assert DB_PASS not in err_buf.getvalue()

    expected_first = stage == "pending_programming_error"
    assert claim_store.release_calls == [
        (job_0.job_id, expected_first),
        (job_1.job_id, True),
        (job_2.job_id, True),
    ]
    aclose_idx = events.index("aclose")
    first_tag = (
        f"release_done:{job_0.job_id.value}"
        if expected_first
        else f"release_retained:{job_0.job_id.value}"
    )
    assert events.index(first_tag) < aclose_idx
    assert events.index(f"release_done:{job_1.job_id.value}") < aclose_idx
    assert events.index(f"release_done:{job_2.job_id.value}") < aclose_idx
    assert any(
        events.index(tag) < aclose_idx
        for tag in ("consumer_cancelled", "consumer_stopped")
        if tag in events
    )


def test_real_runner_cleanup_continues_after_release_error_and_process_lease_release_failure() -> (
    None
):
    # (a) Per-lease _cleanup failure on job_0 still releases job_1 and job_2 with sanitized note.
    store = InMemoryStore()
    job_0, job_1, job_2 = sorted(
        [_seed_job(store), _seed_job(store), _seed_job(store)],
        key=lambda j: j.job_id.value,
    )
    events: list[str] = []
    claim_store = _InMemoryClaimStore(store, events)
    orig_release = claim_store.release_lease
    fatal = sa_exc.ProgrammingError(
        "SELECT 1", {}, psycopg.errors.UndefinedTable("missing")
    )

    async def flaky_release(lease: Lease) -> bool:
        if lease.job_id == job_0.job_id:
            raise ConnectionError(f"cleanup db error {DB_PASS}")
        return await orig_release(lease)

    claim_store.leased_uow_factory = _make_failing_uow_factory(fatal)  # type: ignore[method-assign]
    claim_store.release_lease = flaky_release  # type: ignore[method-assign]
    runner = PostgresDeliveryWorkerRunner(
        store=claim_store,
        revalidator=_StaticApprovingRevalidator(),
        transport=AsyncMock(),
        worker_id="notification-worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )

    with pytest.raises(sa_exc.ProgrammingError) as caught:
        asyncio.run(runner.run_batch(limit=3))
    assert caught.value is fatal
    notes = getattr(caught.value, "__notes__", [])
    assert notes == ["Lease cleanup failed; expiry will permit recovery"]
    assert DB_PASS not in "".join(notes)
    assert claim_store.release_calls == [(job_1.job_id, True), (job_2.job_id, True)]

    # (b) Fatal release_lease error inside _process_lease (on ConcurrentNotificationUpdateError)
    # still cleans up remaining pending leases in the batch.
    store_b = InMemoryStore()
    b0, b1 = sorted(
        [_seed_job(store_b), _seed_job(store_b)], key=lambda j: j.job_id.value
    )
    events_b: list[str] = []
    claims_b = _InMemoryClaimStore(store_b, events_b)
    orig_release_b = claims_b.release_lease
    release_fatal = sa_exc.ProgrammingError(
        "UPDATE notification.delivery_jobs",
        {},
        psycopg.errors.InsufficientPrivilege("denied"),
    )

    async def fail_b0_release(lease: Lease) -> bool:
        if lease.job_id == b0.job_id:
            raise release_fatal
        return await orig_release_b(lease)

    claims_b.leased_uow_factory = _make_failing_uow_factory(  # type: ignore[method-assign]
        del_ports.ConcurrentNotificationUpdateError("stale")
    )
    claims_b.release_lease = fail_b0_release  # type: ignore[method-assign]
    runner_b = PostgresDeliveryWorkerRunner(
        store=claims_b,
        revalidator=_StaticApprovingRevalidator(),
        transport=AsyncMock(),
        worker_id="notification-worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )

    with pytest.raises(sa_exc.ProgrammingError) as caught_b:
        asyncio.run(runner_b.run_batch(limit=2))
    assert caught_b.value is release_fatal
    assert claims_b.release_calls == [(b1.job_id, True)]

    # (c) Fatal release_lease error after NOT_DUE_YET cleans up remaining pending leases.
    store_c = InMemoryStore()
    c0, c1 = sorted(
        [_seed_job(store_c), _seed_job(store_c)], key=lambda j: j.job_id.value
    )
    events_c: list[str] = []
    claims_c = _InMemoryClaimStore(store_c, events_c)
    orig_release_c = claims_c.release_lease
    not_due_fatal = sa_exc.ProgrammingError(
        "UPDATE notification.delivery_jobs",
        {},
        psycopg.errors.InsufficientPrivilege("denied"),
    )

    async def fail_c0_release(lease: Lease) -> bool:
        if lease.job_id == c0.job_id:
            raise not_due_fatal
        return await orig_release_c(lease)

    claims_c.release_lease = fail_c0_release  # type: ignore[method-assign]
    # Advance stored job_0 next_attempt_at into the future after claim -> NOT_DUE_YET.
    orig_claim_c = claims_c.claim_due_jobs

    async def claim_then_defer(
        *, worker_id: str, now: datetime, lease_duration: timedelta, limit: int
    ) -> tuple[Lease, ...]:
        leased = await orig_claim_c(
            worker_id=worker_id, now=now, lease_duration=lease_duration, limit=limit
        )
        store_c.by_job_id[c0.job_id] = replace(
            store_c.by_job_id[c0.job_id], next_attempt_at=now + timedelta(minutes=5)
        )
        return leased

    claims_c.claim_due_jobs = claim_then_defer  # type: ignore[method-assign]
    runner_c = PostgresDeliveryWorkerRunner(
        store=claims_c,
        revalidator=_StaticApprovingRevalidator(),
        transport=AsyncMock(),
        worker_id="notification-worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )

    with pytest.raises(sa_exc.ProgrammingError) as caught_c:
        asyncio.run(runner_c.run_batch(limit=2))
    assert caught_c.value is not_due_fatal
    assert claims_c.release_calls == [(c1.job_id, True)]


def test_real_runner_transient_cleanup_with_concurrent_stop_exits_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryStore()
    job_0, job_1 = sorted(
        [_seed_job(store), _seed_job(store)], key=lambda j: j.job_id.value
    )
    events: list[str] = []
    claim_store = _InMemoryClaimStore(store, events)
    release_entered = asyncio.Event()
    release_unblock = asyncio.Event()
    shield_cancelled = _install_worker_shield_tracker(monkeypatch)
    orig_release = claim_store.release_lease

    async def pausing_release(lease: Lease) -> bool:
        if lease.job_id == job_0.job_id:
            release_entered.set()
            await release_unblock.wait()
        return await orig_release(lease)

    async def transient_verify(
        lease: Lease, attempt_id: v.DeliveryAttemptId, *, now: datetime
    ) -> tuple[datetime, datetime] | None:
        del lease, attempt_id, now
        raise sa_exc.DisconnectionError("transient disconnect")

    claim_store.release_lease = pausing_release  # type: ignore[method-assign]
    claim_store.verify_active_attempt_lease = transient_verify  # type: ignore[method-assign]
    runner = PostgresDeliveryWorkerRunner(
        store=claim_store,
        revalidator=_StaticApprovingRevalidator(),
        transport=AsyncMock(),
        worker_id="notification-worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=timedelta(seconds=30),
        attempt_lease_duration=timedelta(seconds=60),
    )
    rt = _HarnessRuntime(runner=runner, events=events)
    stop_event = asyncio.Event()
    out_buf, err_buf = io.StringIO(), io.StringIO()
    ntf_logging.configure_notification_logging(level=logging.INFO, stream=out_buf)

    async def execute() -> int:
        task = asyncio.create_task(
            cli.run_notification_worker(
                rt, stop_event=stop_event, err_stream=err_buf, install_signals=False
            )
        )
        await asyncio.wait_for(release_entered.wait(), timeout=2.0)
        stop_event.set()
        await asyncio.wait_for(shield_cancelled.wait(), timeout=2.0)
        release_unblock.set()
        return await asyncio.wait_for(task, timeout=2.0)

    rc = asyncio.run(execute())

    assert rc == 0
    assert err_buf.getvalue() == ""
    assert claim_store.release_calls == [(job_0.job_id, False), (job_1.job_id, True)]
    aclose_idx = events.index("aclose")
    assert events.index(f"release_retained:{job_0.job_id.value}") < aclose_idx
    assert events.index(f"release_done:{job_1.job_id.value}") < aclose_idx
