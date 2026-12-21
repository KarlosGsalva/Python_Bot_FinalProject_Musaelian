"""Transactional delivery through the restricted PostgreSQL runtime role."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from notification.db.engine import (
    create_notification_database_engine as engine_for,
)
from notification.db.engine import (
    create_notification_session_factory,
)
from notification.db.settings import NotificationDatabaseSettings as Settings
from notification.delivery.application import (
    ports,
)
from notification.delivery.application import (
    worker_outcomes as wo,
)
from notification.delivery.application import (
    worker_ports as wp,
)
from notification.delivery.application.acceptance import (
    AcceptNotificationIntentResult as Result,
)
from notification.delivery.application.acceptance import (
    NotificationDeliveryAcceptanceService as Service,
)
from notification.delivery.application.worker import (
    NotificationDeliveryWorkerService as Worker,
)
from notification.delivery.domain import values as v
from notification.delivery.domain.classification import (
    RevalidationFailure,
    TelegramFailure,
)
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure.repository import (
    PostgresNotificationDeliveryRepository as Repo,
)
from notification.delivery.infrastructure.tables import (
    delivery_attempts as attempts,
)
from notification.delivery.infrastructure.tables import (
    delivery_jobs as jobs,
)
from notification.delivery.infrastructure.uow import (
    PostgresNotificationDeliveryUnitOfWork as Unit,
)

pytestmark = pytest.mark.postgres
NOW = datetime(2026, 12, 21, 12, 30, 45, 654321, tzinfo=UTC)
LATER = NOW + timedelta(seconds=1)
CATEGORY = v.NotificationCategory.LISTING_MODERATION_APPROVED
DEST = v.TelegramDestinationId(987654321)
Conflict = ports.ConcurrentNotificationUpdateError


def pending() -> Job:
    intent = v.LogicalNotificationIntent(
        v.SourceEventId(uuid4()),
        CATEGORY.value,
        CATEGORY,
        v.RecipientUserId(uuid4()),
        v.TargetEntityId(uuid4()),
        1,
        LATER,
    )
    return Job(v.NotificationJobId(uuid4()), intent, NOW)


def start(job: Job) -> Job:
    return job.start_attempt(
        v.DeliveryAttemptId(uuid4()), destination_id=DEST, started_at=NOW
    )


def unit(engine: AsyncEngine) -> Unit:
    return Unit(create_notification_session_factory(engine))


def service(engine: AsyncEngine, key: v.NotificationJobId) -> Service:
    return Service(lambda: unit(engine), clock=lambda: NOW, job_id_factory=lambda: key)


def scenario(
    check: Callable[[AsyncEngine], Awaitable[None]],
) -> Callable[[Settings], None]:
    def run(notification_database_settings: Settings) -> None:
        command.upgrade(
            Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head"
        )

        async def execute() -> None:
            engine = engine_for(notification_database_settings)
            try:
                await asyncio.wait_for(check(engine), 30)
            finally:
                await engine.dispose()

        asyncio.run(execute())

    return run


async def insert(engine: AsyncEngine, *batch: Job) -> None:
    async with unit(engine) as u:
        for job in batch:
            await u.jobs.add(job)
        await u.commit()


async def verify(engine: AsyncEngine, job: Job, version: int) -> None:
    async with unit(engine) as u:
        assert await u.jobs.get_by_id(job.job_id) == job
        assert await u.jobs.get_by_source_event_id(job.intent.source_event_id) == job
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                sa.select(jobs.c.row_version).where(jobs.c.job_id == job.job_id.value)
            )
            == version
        )


@scenario
async def test_redelivery(engine: AsyncEngine) -> None:
    original = Repo._exists
    for size, same_key, conflicting in [
        (8, False, False),
        (2, True, False),
        (2, False, True),
    ]:
        job = pending()
        barrier = asyncio.Barrier(size)

        async def synchronize(
            repo: Repo,
            condition: sa.ColumnElement[bool],
            gate: asyncio.Barrier = barrier,
        ) -> bool:
            found = await original(repo, condition)
            if not found:
                await asyncio.wait_for(gate.wait(), 8)
            return found

        calls = [
            service(engine, job.job_id if same_key else pending().job_id).accept_intent(
                replace(job.intent, content_version=1 + int(conflicting and idx == 1))
            )
            for idx in range(size)
        ]
        with patch.object(Repo, "_exists", synchronize):
            results = await asyncio.wait_for(
                asyncio.gather(*calls, return_exceptions=True), 15
            )
        winners = [r.job for r in results if isinstance(r, Result) and r.created]
        assert len(winners) == 1
        winner = winners[0]
        if conflicting:
            assert (
                sum(
                    isinstance(r, ports.ConflictingNotificationIntentError)
                    for r in results
                )
                == 1
            )
        else:
            assert results.count(Result(winner, False)) == size - 1
        await verify(engine, winner, 1)
        async with engine.connect() as conn:
            assert (
                await conn.scalar(
                    sa.select(sa.func.count())
                    .select_from(jobs)
                    .where(jobs.c.source_event_id == job.intent.source_event_id.value)
                )
                == 1
            )


@scenario
async def test_batch(engine: AsyncEngine) -> None:
    committed = start(pending())
    await insert(engine, committed)
    local = start(pending())
    async with unit(engine) as u:
        for collision in [
            replace(local, intent=committed.intent),
            replace(local, job_id=pending().job_id, intent=committed.intent),
            replace(local, job_id=committed.job_id, intent=pending().intent),
            replace(committed, job_id=pending().job_id, intent=pending().intent),
        ]:
            await u.jobs.add(local)
            expected = (
                ports.DuplicateSourceEventError
                if collision.intent == committed.intent
                else Conflict
            )
            with pytest.raises(expected) as caught:
                await u.jobs.add(collision)
            for private in [
                str(DEST.value),
                str(collision.intent.recipient_user_id.value),
                "postgresql",
            ]:
                assert private not in str(caught.value)
            await u.commit()
            assert (
                await u.jobs.get_by_source_event_id(local.intent.source_event_id)
                is None
            )
            async with engine.connect() as conn:
                assert (
                    await conn.scalar(
                        sa.select(attempts.c.attempt_id).where(
                            attempts.c.job_id == local.job_id.value
                        )
                    )
                    is None
                )
        await u.jobs.add(local)
        await u.rollback()
        assert await u.jobs.get_by_id(local.job_id) is None
        await u.jobs.add(local)
        await u.commit()
        with pytest.raises(Conflict):
            await u.jobs.save(local)
        with pytest.raises(ports.NotificationJobNotFoundError):
            await u.jobs.save(pending())
        assert await u.jobs.get_by_id(local.job_id) == local
        with pytest.raises(Conflict):
            await u.jobs.save(replace(local, intent=pending().intent))
        assert await u.jobs.get_by_id(local.job_id) == local
    other = pending()
    with pytest.raises(ValueError):
        async with unit(engine) as u:
            await u.jobs.add(other)
            raise ValueError
    async with unit(engine) as u:
        assert await u.jobs.get_by_id(other.job_id) is None
    await verify(engine, local, 1)


@scenario
async def test_multi_step(engine: AsyncEngine) -> None:
    job = pending()
    await insert(engine, job)
    active = start(job)
    async with unit(engine) as u:
        assert await u.jobs.get_by_id(job.job_id) == job
        other = replace(active, job_id=pending().job_id, intent=pending().intent)
        await u.jobs.add(other)
        with pytest.raises(Conflict):
            await u.jobs.save(active)
        await u.commit()
        assert await u.jobs.get_by_id(other.job_id) is None
        assert await u.jobs.get_by_id(job.job_id) == job
        failed = active.record_recoverable_failure(
            active.attempts[0].attempt_id,
            failed_at=LATER,
            error_code="TELEGRAM_RATE_LIMITED",
            retry_after=timedelta(microseconds=123),
        )
        due = LATER + timedelta(minutes=1)
        scheduled = failed.schedule_retry(next_attempt_at=due, recorded_at=LATER)
        deferred = wo.settle_revalidation(
            scheduled, due, RevalidationFailure.TIMEOUT.classify()
        ).job
        assert deferred.deferral_until
        for state in [active, failed, scheduled, deferred]:
            await u.jobs.save(state)
        await verify(engine, job, 1)
        await u.commit()
    await verify(engine, deferred, 5)


async def blocked(engine: AsyncEngine, a: int, b: int) -> None:
    async with engine.connect() as conn:
        while not await conn.scalar(
            sa.text(
                "SELECT :a = ANY(pg_blocking_pids(pid)) FROM pg_stat_activity WHERE pid=:b"
            ),
            {"a": a, "b": b},
        ):
            pass


@scenario
async def test_optimistic(engine: AsyncEngine) -> None:
    for live in (False, True):
        job = pending()
        await insert(engine, job)
        winner = start(job)
        async with unit(engine) as a, unit(engine) as b:
            assert await a.jobs.get_by_id(job.job_id) == job
            await a.jobs.save(winner)
            assert await b.jobs.get_by_id(job.job_id) == job
            if live:
                pid = sa.text("select pg_backend_pid()")
                first = await a._session.scalar(pid)
                second = await b._session.scalar(pid)
                task = asyncio.create_task(b.jobs.save(start(job)))
                try:
                    await asyncio.wait_for(blocked(engine, first, second), 6)
                finally:
                    await a.commit()
                    with pytest.raises(Conflict):
                        await asyncio.wait_for(task, 6)
            else:
                await a.commit()
                with pytest.raises(Conflict):
                    await b.jobs.save(start(job))
        await verify(engine, winner, 2)


@scenario
async def test_broker_race(engine: AsyncEngine) -> None:
    job = pending()
    await insert(engine, job)
    barrier = asyncio.Barrier(2)
    original = Repo.save

    async def synchronize(repo: Repo, updated: Job) -> None:
        await asyncio.wait_for(barrier.wait(), 5)
        await original(repo, updated)

    api = service(engine, job.job_id)
    with patch.object(Repo, "save", synchronize):
        results = await asyncio.wait_for(
            asyncio.gather(
                *(
                    api.record_broker_acknowledgement(job.job_id, acknowledged_at=at)
                    for at in (NOW, LATER)
                ),
                return_exceptions=True,
            ),
            12,
        )
    assert sum(isinstance(r, Conflict) for r in results) == 1
    (winner,) = [r for r in results if isinstance(r, Job)]
    await verify(engine, winner, 2)


@scenario
async def test_timezone(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "begin")
    def set_timezone(connection: sa.Connection) -> None:
        connection.exec_driver_sql("SET LOCAL TIME ZONE 'Europe/Bucharest'")

    job = start(pending())
    await insert(engine, job)
    async with engine.begin() as conn:
        raw = await conn.scalar(
            sa.select(jobs.c.accepted_at).where(jobs.c.job_id == job.job_id.value)
        )
        assert raw and raw.utcoffset() not in (None, timedelta(0))
    async with unit(engine) as u:
        by_id = await u.jobs.get_by_id(job.job_id)
        await u.rollback()
        by_source = await u.jobs.get_by_source_event_id(job.intent.source_event_id)
    replay = await service(engine, job.job_id).accept_intent(job.intent)
    assert not replay.created
    for loaded in (by_id, by_source, replay.job):
        assert loaded == job
        for stamp in (
            loaded.accepted_at,
            loaded.intent.occurred_at,
            loaded.attempts[0].started_at,
        ):
            assert stamp.tzinfo is UTC and stamp.utcoffset() == timedelta(0)


def histories() -> list[Job]:
    limited = start(pending())
    unknown = start(pending())
    due = NOW + timedelta(hours=3)
    deferred = replace(
        pending(),
        consecutive_revalidation_deferrals=5,
        deferral_until=due,
        next_attempt_at=due,
        updated_at=NOW + timedelta(hours=1),
    )
    return [
        pending(),
        start(pending()),
        limited.record_recoverable_failure(
            limited.attempts[0].attempt_id,
            failed_at=LATER,
            error_code="TELEGRAM_RATE_LIMITED",
            retry_after=timedelta(microseconds=123),
        ),
        unknown.record_unknown_outcome(
            unknown.attempts[0].attempt_id, recorded_at=LATER, reason_code="timeout"
        ),
        deferred,
        pending()
        .suppress(suppressed_at=LATER, reason_code="hidden")
        .record_broker_delivery_acknowledgement(acknowledged_at=due),
        replace(deferred, job_id=pending().job_id, intent=pending().intent).terminate(
            terminated_at=due, reason_code="REVALIDATION_UNAVAILABLE_EXHAUSTED"
        ),
    ]


async def deliver(engine: AsyncEngine) -> Job:
    job = pending()
    api = service(engine, job.job_id)
    assert await api.accept_intent(job.intent) == Result(job, True)
    await api.record_broker_acknowledgement(job.job_id)
    intent = job.intent
    revalidator = AsyncMock()
    revalidator.revalidate.return_value = wp.RevalidationApproved(
        intent.source_event_id,
        intent.recipient_user_id,
        intent.target_entity_id,
        1,
        DEST,
        wp.ModerationContext(CATEGORY, "Cabin", True),
    )
    transport = AsyncMock()
    transport.send.return_value = wp.TelegramSendFailed(
        TelegramFailure.UNCERTAIN_5XX.classify()
    )
    now = LATER
    worker = Worker(
        lambda: unit(engine),
        revalidator,
        transport,
        clock=lambda: now,
        attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
    )
    first = await worker.process_job(job.job_id)
    assert (
        first.kind is wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED and first.next_attempt_at
    )
    now = first.next_attempt_at
    transport.send.return_value = wp.TelegramSendAccepted(v.TelegramMessageId(123), now)
    result = await worker.process_job(job.job_id)
    assert result.kind is wo.WorkerOutcomeKind.ACKNOWLEDGED
    return result.job


async def inspect_history(engine: AsyncEngine, job: Job) -> None:
    async with unit(engine) as u:
        loaded = await u.jobs.get_by_id(job.job_id)
        assert loaded == job
        await u.commit()
        assert await u.jobs.get_by_source_event_id(job.intent.source_event_id) == job
    assert loaded.intent.occurred_at > loaded.accepted_at
    assert loaded.has_ambiguous_attempt is any(
        a.outcome.name == "UNKNOWN" for a in job.attempts
    )
    assert loaded.is_definite_failure is (
        job.status.name in {"RECOVERABLE_FAILURE", "TERMINAL_FAILURE"}
    )
    evidence = loaded.acceptance_evidence
    terminal = job.suppressed_at or job.terminated_at
    if job.status.name == "ACKNOWLEDGED":
        assert (
            evidence
            and evidence.proves_api_acceptance
            and not evidence.proves_user_read
            and not evidence.read_state_known
        )
        assert (
            evidence.attempt_id == job.attempts[1].attempt_id
            and evidence.destination_id == DEST
        )
        assert evidence.telegram_message_id == v.TelegramMessageId(123)
        assert evidence.acknowledged_at == job.attempts[1].completed_at
        terminal = evidence.acknowledged_at
    else:
        assert evidence is None
    if job.suppressed_at:
        assert job.updated_at and job.suppressed_at < job.updated_at
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                sa.select(jobs.c.terminal_at).where(jobs.c.job_id == job.job_id.value)
            )
            == terminal
        )
        if not job.attempts:
            assert not (
                await conn.execute(
                    sa.select(attempts.c.destination_id).where(
                        attempts.c.job_id == job.job_id.value
                    )
                )
            ).all()


async def replay_terminal(engine: AsyncEngine, job: Job) -> None:
    api = service(engine, job.job_id)
    query = sa.select(jobs).where(jobs.c.job_id == job.job_id.value)
    async with engine.connect() as conn:
        before = (await conn.execute(query)).one()
        count = sa.select(sa.func.count()).select_from(jobs)
        total = await conn.scalar(count)
        assert await api.accept_intent(job.intent) == Result(job, False)
        assert await api.record_broker_acknowledgement(job.job_id) == job
        with pytest.raises(v.NotificationStateError):
            await api.record_broker_acknowledgement(job.job_id, acknowledged_at=LATER)
        revalidator, transport = AsyncMock(), AsyncMock()
        worker = Worker(
            lambda: unit(engine),
            revalidator,
            transport,
            clock=lambda: LATER + timedelta(days=1),
            attempt_id_factory=lambda: v.DeliveryAttemptId(uuid4()),
        )
        assert (
            await worker.process_job(job.job_id)
        ).kind is wo.WorkerOutcomeKind.ALREADY_TERMINAL
        revalidator.revalidate.assert_not_called()
        transport.send.assert_not_called()
        assert (await conn.execute(query)).one() == before
        assert await conn.scalar(count) == total


def test_restart(notification_database_settings: Settings) -> None:
    command.upgrade(Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head")

    async def run() -> None:
        first = engine_for(notification_database_settings)
        try:
            acknowledged = await deliver(first)
            others = histories()
            await insert(first, *others)
        finally:
            await first.dispose()
        second = engine_for(notification_database_settings)
        try:
            for job in [acknowledged, *others]:
                await inspect_history(second, job)
            await replay_terminal(second, acknowledged)
        finally:
            await second.dispose()

    asyncio.run(run())
