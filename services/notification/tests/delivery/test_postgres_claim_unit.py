"""Lease contracts without a database."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from notification.delivery.application import ports
from notification.delivery.application.worker import (
    NotificationDeliveryWorkerService as Worker,
)
from notification.delivery.application.worker_outcomes import WorkerOutcomeKind as Kind
from notification.delivery.domain import values as v
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure.claims import (
    PostgresDeliveryClaimStore as Store,
)
from notification.delivery.infrastructure.leases import DeliveryClaimLease as Lease
from notification.delivery.infrastructure.leases import is_broker_ack_only
from notification.delivery.infrastructure.runner import (
    PostgresDeliveryWorkerRunner as Runner,
)

NOW = datetime(2026, 12, 21, tzinfo=UTC)
BAD = NOW.astimezone(timezone(timedelta(hours=1)))
TTL = timedelta(seconds=30)
KEY = v.NotificationJobId(uuid4())
LEASE = Lease(KEY, "worker", 1, NOW + TTL)
Invalid = v.NotificationValidationError


def test_broker_only() -> None:
    category = v.NotificationCategory.LISTING_MODERATION_APPROVED
    intent = v.LogicalNotificationIntent(
        v.SourceEventId(uuid4()),
        category.value,
        category,
        v.RecipientUserId(uuid4()),
        v.TargetEntityId(uuid4()),
        1,
        NOW,
    )
    job = Job(KEY, intent, NOW)
    ack = job.record_broker_delivery_acknowledgement(acknowledged_at=NOW + TTL)
    assert is_broker_ack_only(job, ack)
    assert not is_broker_ack_only(job, replace(ack, updated_at=NOW + 2 * TTL))
    assert not is_broker_ack_only(job, job)
    assert not is_broker_ack_only(
        job, ack.suppress(suppressed_at=NOW + TTL, reason_code="hidden")
    )


def runner(store: Store) -> Runner:
    return Runner(
        store,
        AsyncMock(),
        AsyncMock(),
        worker_id="worker",
        clock=lambda: NOW,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        lease_duration=TTL,
        attempt_lease_duration=TTL,
    )


def test_validation() -> None:
    bad: Any = None
    with pytest.raises(TypeError):
        Store(bad)
    store = Store(async_sessionmaker())
    for name, value in [
        ("job_id", None),
        ("worker_id", "bad id"),
        ("claim_version", 0),
        ("claim_version", 2**63),
        ("claim_version", True),
        ("lease_expires_at", BAD),
    ]:
        with pytest.raises(Invalid):
            replace(LEASE, **{name: value})
    for name, value in [
        ("worker_id", ""),
        ("attempt_lease_duration", -TTL),
        ("lease_duration", TTL - TTL),
        ("clock", None),
        ("attempt_id_factory", None),
    ]:
        with pytest.raises(Invalid):
            replace(runner(store), **{name: value})
    for limit, now, duration in [
        (0, NOW, TTL),
        (1001, NOW, TTL),
        (True, NOW, TTL),
        (1, BAD, TTL),
        (1, NOW, -TTL),
        (1, NOW, TTL - TTL),
    ]:
        with pytest.raises(Invalid):
            asyncio.run(
                store.claim_due_jobs(
                    worker_id="x", now=now, limit=limit, lease_duration=duration
                )
            )
        with pytest.raises(Invalid):
            asyncio.run(
                store.recover_interrupted_jobs(
                    now=now, limit=limit, attempt_lease_duration=duration
                )
            )
    for worker, at in [("bad id", NOW), ("x", datetime.max.replace(tzinfo=UTC))]:
        with pytest.raises(Invalid):
            asyncio.run(
                store.claim_due_jobs(
                    worker_id=worker, now=at, lease_duration=TTL, limit=1
                )
            )
    with pytest.raises(Invalid):
        asyncio.run(
            store.recover_interrupted_jobs(
                now=datetime.min.replace(tzinfo=UTC),
                attempt_lease_duration=TTL,
                limit=1,
            )
        )


def test_batch_isolation_and_cancel() -> None:
    store = Mock(spec=Store)
    leases = [replace(LEASE, job_id=v.NotificationJobId(uuid4())) for _ in range(4)]
    store.claim_due_jobs.return_value = leases
    batch = runner(store)
    with patch.object(
        Worker,
        "process_job",
        side_effect=[
            ports.ConcurrentNotificationUpdateError(),
            ports.NotificationJobNotFoundError(),
            asyncio.CancelledError(),
        ],
    ) as process:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(batch.run_batch(limit=4))
        assert process.await_count == 3
        assert [c.args[0] for c in store.release_lease.await_args_list] == leases


def test_cancellation_survives_release_failure() -> None:
    store = Mock(spec=Store)
    store.claim_due_jobs.return_value = (
        LEASE,
        replace(LEASE, job_id=v.NotificationJobId(uuid4())),
    )
    store.release_lease.side_effect = [OSError(), True]
    with (
        patch.object(Worker, "process_job", side_effect=asyncio.CancelledError()),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(runner(store).run_batch(limit=2))
    assert store.release_lease.await_count == 2


def test_read_only_results_release() -> None:
    store = Mock(spec=Store)
    store.claim_due_jobs.return_value = [LEASE]
    for kind in (Kind.NOT_DUE_YET, Kind.ALREADY_IN_PROGRESS, Kind.ALREADY_TERMINAL):
        result = Mock(kind=kind)
        with patch.object(Worker, "process_job", return_value=result):
            assert asyncio.run(runner(store).run_batch(limit=1)) == (result,)
        store.release_lease.assert_awaited_once_with(LEASE)
        store.release_lease.reset_mock()


def test_default_batch_sizes() -> None:
    store = Mock(spec=Store)
    store.claim_due_jobs.return_value = ()
    batch = runner(store)
    asyncio.run(batch.run_batch())
    asyncio.run(batch.recover_interrupted())
    assert store.claim_due_jobs.await_args.kwargs["limit"] == 20
    assert store.recover_interrupted_jobs.await_args.kwargs["limit"] == 20
