"""Live PostgreSQL lease, interruption and completion races."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import psycopg
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import event, exc
from sqlalchemy.ext.asyncio import AsyncEngine

from notification.db.engine import (
    create_notification_database_engine,
    create_notification_session_factory,
)
from notification.db.settings import NotificationDatabaseSettings as Settings
from notification.delivery.application import worker_outcomes as wo
from notification.delivery.application import worker_ports as wp
from notification.delivery.application.acceptance import (
    NotificationDeliveryAcceptanceService,
)
from notification.delivery.application.ports import (
    ConcurrentNotificationUpdateError as Conflict,
)
from notification.delivery.application.worker_outcomes import ProcessDeliveryResult
from notification.delivery.application.worker_outcomes import WorkerOutcomeKind as Kind
from notification.delivery.domain import decisions
from notification.delivery.domain import values as v
from notification.delivery.domain.classification import TelegramFailure as Failure
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure.claims import (
    PostgresDeliveryClaimStore as Store,
)
from notification.delivery.infrastructure.leases import DeliveryClaimLease as Lease
from notification.delivery.infrastructure.repository import (
    PostgresNotificationDeliveryRepository as Repo,
)
from notification.delivery.infrastructure.runner import (
    DeliveryLeaseVerificationError,
)
from notification.delivery.infrastructure.runner import (
    LeasedTelegramDeliveryTransport as Guard,
)
from notification.delivery.infrastructure.runner import (
    PostgresDeliveryWorkerRunner as Runner,
)
from notification.delivery.infrastructure.tables import delivery_jobs as jobs
from notification.delivery.infrastructure.uow import (
    PostgresNotificationDeliveryUnitOfWork as Unit,
)

pytestmark = pytest.mark.postgres
TTL = timedelta(seconds=10)
ACTIVE = 2 * TTL
DEST = v.TelegramDestinationId(99)
CATEGORY = v.NotificationCategory.LISTING_MODERATION_APPROVED
c = jobs.c


def attempt_id() -> v.DeliveryAttemptId:
    return v.DeliveryAttemptId(uuid4())


def approve(req: wp.RevalidationRequest) -> wp.RevalidationApproved:
    return wp.RevalidationApproved(
        req.source_event_id,
        req.recipient_user_id,
        req.target_entity_id,
        1,
        DEST,
        wp.ModerationContext(CATEGORY, "Cabin", True),
    )


class Case:
    def __init__(self, engine: AsyncEngine, now: datetime, settings: Settings) -> None:
        self.engine = engine
        self.settings = settings
        self.sessions = create_notification_session_factory(engine)
        self.store = Store(self.sessions)
        self.now = now
        self.revalidator = AsyncMock()
        self.revalidator.revalidate.side_effect = approve
        self.transport = AsyncMock()
        self.transport.send.side_effect = lambda _: self.accepted()
        self.runner = Runner(
            self.store,
            self.revalidator,
            self.transport,
            "a",
            self.clock,
            attempt_id,
            TTL,
            ACTIVE,
        )
        self.api = NotificationDeliveryAcceptanceService(
            lambda: Unit(self.sessions),
            clock=self.clock,
            job_id_factory=lambda: v.NotificationJobId(uuid4()),
        )

    def clock(self) -> datetime:
        return self.now

    def accepted(self) -> wp.TelegramSendAccepted:
        return wp.TelegramSendAccepted(v.TelegramMessageId(123), self.now)

    async def seed(
        self,
        count: int = 1,
        *,
        offset: timedelta = timedelta(),
        terminal: bool = False,
        orphan: bool = False,
    ) -> list[Job]:
        result = []
        async with Unit(self.sessions) as unit:
            for _ in range(count):
                at = self.now + offset
                intent = v.LogicalNotificationIntent(
                    v.SourceEventId(uuid4()),
                    CATEGORY.value,
                    CATEGORY,
                    v.RecipientUserId(uuid4()),
                    v.TargetEntityId(uuid4()),
                    1,
                    at,
                )
                job = Job(v.NotificationJobId(uuid4()), intent, at)
                if terminal:
                    job = job.suppress(suppressed_at=at, reason_code="hidden")
                if orphan:
                    job = job.start_attempt(
                        attempt_id(), destination_id=DEST, started_at=at
                    )
                await unit.jobs.add(job)
                result.append(job)
            await unit.commit()
        return sorted(result, key=lambda j: j.job_id.value)

    async def load(self, job: Job) -> Job:
        async with Unit(self.sessions) as unit:
            stored = await unit.jobs.get_by_id(job.job_id)
            assert stored
            return stored

    async def row(self, job: Job) -> sa.Row[Any]:
        async with self.engine.connect() as conn:
            return (
                await conn.execute(sa.select(jobs).where(c.job_id == job.job_id.value))
            ).one()

    async def claim(self, limit: int = 1, worker: str = "a") -> tuple[Lease, ...]:
        return await self.store.claim_due_jobs(
            worker_id=worker, now=self.now, lease_duration=TTL, limit=limit
        )

    def leased(self, lease: Lease) -> Unit:
        return self.store.leased_uow_factory(
            lease, clock=self.clock, attempt_lease_duration=ACTIVE
        )()

    async def run(self) -> ProcessDeliveryResult:
        (result,) = await self.runner.run_batch(limit=1)
        return result

    async def recover(self) -> ProcessDeliveryResult:
        (result,) = await self.runner.recover_interrupted(limit=1)
        return result


def scenario(check: Callable[[Case], Awaitable[None]]) -> Callable[[Settings], None]:
    def run(notification_database_settings: Settings) -> None:
        command.upgrade(
            Config(Path(__file__).resolve().parents[2] / "alembic.ini"), "head"
        )

        async def execute() -> None:
            engine = create_notification_database_engine(notification_database_settings)
            try:
                # Earlier than all persisted work, including a previous suite run.
                async with engine.connect() as conn:
                    earliest = await conn.scalar(sa.select(sa.func.min(c.accepted_at)))
                now = (earliest or datetime(2026, 1, 1, tzinfo=UTC)).astimezone(
                    UTC
                ) - timedelta(days=4)
                await asyncio.wait_for(
                    check(Case(engine, now, notification_database_settings)), 30
                )
            finally:
                await engine.dispose()

        asyncio.run(execute())

    return run


@scenario
async def test_skip_locked_and_overlapping_batches(db: Case) -> None:
    (early,) = await db.seed(offset=-TTL)
    group = await db.seed(9)
    await db.seed(offset=TTL)
    await db.seed(terminal=True)
    async with db.engine.begin() as conn:
        await conn.execute(
            sa.select(c.job_id)
            .where(c.job_id == group[0].job_id.value)
            .with_for_update()
        )
        first = await asyncio.wait_for(db.claim(3), 3)
        assert [x.job_id for x in first] == [
            early.job_id,
            group[1].job_id,
            group[2].job_id,
        ]
        barrier = asyncio.Barrier(4)

        async def claim(index: int) -> tuple[Lease, ...]:
            await barrier.wait()
            return await db.claim(2, str(index))

        batches = await asyncio.gather(*(claim(n) for n in range(4)))
        claimed = [x for batch in batches for x in batch]
        assert len(claimed) == 6
        assert {x.job_id for x in claimed} == {j.job_id for j in group[3:]}
        for batch in batches:
            assert list(batch) == sorted(batch, key=lambda x: x.job_id.value)
    for lease in (*first, *claimed):
        assert await db.store.release_lease(lease)

    async def run(index: int) -> tuple[ProcessDeliveryResult, ...]:
        await barrier.wait()
        return await replace(db.runner, worker_id=str(index)).run_batch(limit=3)

    results = await asyncio.gather(*(run(n) for n in range(4)))
    assert {
        r.job.job_id for batch in results for r in batch if r.kind is Kind.ACKNOWLEDGED
    } == {j.job_id for j in [early, *group]}
    assert db.transport.send.await_count == db.revalidator.revalidate.await_count == 10


@scenario
async def test_fences(db: Case) -> None:
    a, b = await db.seed(2)
    first, second = await db.claim(2)
    assert first.claim_version == second.claim_version == 1
    async with db.leased(first) as u:
        for action in (
            u.jobs.get_by_id(b.job_id),
            u.jobs.save(b),
            u.jobs.add(a),
            u.jobs.get_by_source_event_id(a.intent.source_event_id),
        ):
            with pytest.raises(Conflict):
                await action
    async with Unit(db.sessions) as u:
        assert await u.jobs.get_by_id(a.job_id) == a
        with pytest.raises(Conflict):
            await u.jobs.save(a.suppress(suppressed_at=db.now, reason_code="hidden"))
    await db.api.record_broker_acknowledgement(a.job_id)
    row = await db.row(a)
    assert (
        row.locked_by == "a"
        and row.claim_version == 1
        and row.lease_expires_at == first.lease_expires_at
    )
    db.now += TTL
    async with db.leased(first) as u:
        with pytest.raises(Conflict):
            await u.jobs.get_by_id(a.job_id)
    (fresh,) = await db.claim()
    assert fresh.job_id == a.job_id and fresh.claim_version == 2
    assert not await db.store.release_lease(first)
    async with db.leased(first) as u:
        with pytest.raises(Conflict):
            await u.jobs.get_by_id(a.job_id)
    assert await db.store.release_lease(fresh)

    def delayed(req: wp.RevalidationRequest) -> wp.RevalidationApproved:
        db.now += TTL
        return approve(req)

    db.revalidator.revalidate.side_effect = delayed
    assert not await db.runner.run_batch(limit=1)
    assert not (await db.load(a)).attempts
    db.transport.send.assert_not_awaited()


@scenario
async def test_expired_multistep(db: Case) -> None:
    for failure, status in [
        (None, "ACKNOWLEDGED"),
        (Failure.RATE_LIMITED, "RECOVERABLE_FAILURE"),
        (Failure.UNCERTAIN_5XX, "UNKNOWN"),
    ]:
        (job,) = await db.seed(offset=-TTL)

        async def finish(
            _: object, kind: Failure | None = failure
        ) -> wp.TelegramSendResult:
            db.now += ACTIVE
            return wp.TelegramSendFailed(kind.classify()) if kind else db.accepted()

        db.transport.send.side_effect = finish
        result = await db.run()
        assert result.job.job_id == job.job_id and result.job.status.name == status
        assert (await db.row(job)).locked_by is None
        if status == "RECOVERABLE_FAILURE":
            assert result.job.next_attempt_at == db.now + timedelta(seconds=30)
            (lease,) = await db.store.claim_due_jobs(
                worker_id="park",
                now=db.now + timedelta(seconds=30),
                lease_duration=timedelta(days=1),
                limit=1,
            )
            assert lease.job_id == job.job_id
        if status == "UNKNOWN":
            assert result.job.next_attempt_at
            db.now = result.job.next_attempt_at
            final = await db.run()
            assert final.job.terminal_reason_code == "UNKNOWN_OUTCOME_BUDGET_EXHAUSTED"
            assert (await db.row(job)).locked_by is None


async def unlocked(db: Case, job: Job) -> None:
    async with db.engine.begin() as conn:
        assert await conn.scalar(
            sa.select(c.job_id)
            .where(c.job_id == job.job_id.value)
            .with_for_update(nowait=True)
        )


@scenario
async def test_broker_orderings(db: Case) -> None:
    (before,) = await db.seed()

    async def during_send(_: object) -> wp.TelegramSendAccepted:
        await db.api.record_broker_acknowledgement(before.job_id)
        return db.accepted()

    db.transport.send.side_effect = during_send
    assert (await db.run()).job.acceptance_evidence
    stored = await db.load(before)
    assert (
        stored.acceptance_evidence and stored.broker_delivery_acknowledged_at == db.now
    )

    (after,) = await db.seed()
    db.transport.send.side_effect = lambda _: db.accepted()
    locked = asyncio.Event()
    resume = asyncio.Event()
    save = Repo.save

    async def pause(repo: Repo, job: Job) -> None:
        if job.acceptance_evidence and not job.broker_delivery_acknowledged_at:
            locked.set()
            await resume.wait()
        await save(repo, job)

    with patch.object(Repo, "save", pause):
        worker = asyncio.create_task(db.run())
        await locked.wait()
        ack = asyncio.create_task(db.api.record_broker_acknowledgement(after.job_id))
        async with db.engine.connect() as conn:
            query = sa.text("""SELECT EXISTS (SELECT 1 FROM pg_stat_activity
                WHERE datname=current_database() AND usename=current_user
                AND query LIKE 'UPDATE notification.delivery_jobs%'
                AND cardinality(pg_blocking_pids(pid))>0)""")
            while not await conn.scalar(query):
                assert not ack.done()
                await conn.execute(sa.text("SELECT pg_stat_clear_snapshot()"))
        resume.set()
        accepted = await worker
        with pytest.raises(Conflict):
            await ack
    terminal = (await db.row(after)).terminal_at
    assert accepted.job.acceptance_evidence and terminal == db.now
    db.now += TTL
    await db.api.record_broker_acknowledgement(after.job_id)
    stored = await db.load(after)
    assert stored.broker_delivery_acknowledged_at == db.now
    assert stored.acceptance_evidence == accepted.job.acceptance_evidence
    assert (await db.row(after)).terminal_at == terminal


@scenario
async def test_paused_dispatch(db: Case) -> None:
    send = Guard.send
    for recover_first in (True, False):
        (job,) = await db.seed(offset=-TTL)
        paused = asyncio.Event()
        resume = asyncio.Event()

        async def guard(
            transport: Guard,
            request: wp.TelegramSendRequest,
            entered: asyncio.Event = paused,
            proceed: asyncio.Event = resume,
        ) -> wp.TelegramSendResult:
            entered.set()
            await proceed.wait()
            return await send(transport, request)

        with patch.object(Guard, "send", guard):
            worker = asyncio.create_task(db.runner.run_batch(limit=1))
            await paused.wait()
            db.now += ACTIVE
            if recover_first:
                assert (await db.recover()).kind is Kind.UNKNOWN_SCHEDULED
            snapshot = await db.row(job)
            assert snapshot.claim_version == (2 if recover_first else 1)
            resume.set()
            assert not await worker
            assert snapshot == await db.row(job)
        if not recover_first:
            assert snapshot.status == "IN_PROGRESS"
            await db.recover()
        assert (await db.load(job)).attempts[-1].outcome_code == "TELEGRAM_INTERRUPTED"
        db.transport.send.assert_not_awaited()


async def cancel(db: Case, job: Job, *, sending: bool = True) -> None:
    entered = asyncio.Event()

    async def block(_: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    target = db.transport.send if sending else db.revalidator.revalidate
    previous = target.side_effect
    target.side_effect = block
    worker = asyncio.create_task(db.runner.run_batch(limit=1))
    await entered.wait()
    await unlocked(db, job)
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    target.side_effect = previous
    row = await db.row(job)
    if sending:
        assert row.locked_by == "a" and row.status == "IN_PROGRESS"
        assert row.lease_expires_at == db.now + ACTIVE
    else:
        assert row.locked_by is None and row.status == "PENDING"


def utc(job: Job) -> None:
    dates = [
        job.accepted_at,
        job.intent.occurred_at,
        job.updated_at,
        job.next_attempt_at,
    ]
    for a in job.attempts:
        dates.extend([a.started_at, a.completed_at])
    if job.acceptance_evidence:
        dates.append(job.acceptance_evidence.acknowledged_at)
    assert all(t.tzinfo is UTC for t in dates if t is not None)


@scenario
async def test_cancel_recover_retry_and_restart(db: Case) -> None:
    @event.listens_for(db.engine.sync_engine, "begin")
    def zone(conn: sa.Connection) -> None:
        conn.exec_driver_sql("SET LOCAL TIME ZONE 'Europe/Bucharest'")

    (job,) = await db.seed()
    (lease,) = await db.claim()
    assert lease.lease_expires_at.tzinfo is UTC
    assert await db.store.release_lease(lease)
    await cancel(db, job, sending=False)
    await cancel(db, job)
    assert not await db.runner.recover_interrupted(limit=1)
    db.now += ACTIVE
    recovered = await db.recover()
    assert recovered.kind is Kind.UNKNOWN_SCHEDULED
    assert recovered.is_ambiguous_retry and recovered.duplicate_risk_accepted
    assert (
        recovered.attempt and recovered.attempt.outcome_code == "TELEGRAM_INTERRUPTED"
    )
    utc(recovered.job)
    assert recovered.next_attempt_at
    db.now = recovered.next_attempt_at
    (result,) = await replace(db.runner, worker_id="b").run_batch(limit=1)
    assert result.kind is Kind.ACKNOWLEDGED and result.job.attempt_count == 2
    utc(result.job)
    await db.engine.dispose()
    fresh = create_notification_database_engine(db.settings)
    try:
        loaded = await Case(fresh, db.now, db.settings).load(job)
        assert loaded == result.job
        assert (
            loaded.has_ambiguous_attempt is True and loaded.is_definite_failure is False
        )
        assert loaded.attempts[0].outcome is v.DeliveryOutcome.UNKNOWN
        assert loaded.attempts[0].outcome_code == "TELEGRAM_INTERRUPTED"
        assert (
            loaded.acceptance_evidence
            and loaded.acceptance_evidence == result.job.acceptance_evidence
        )
    finally:
        await fresh.dispose()


@scenario
async def test_interrupt_budgets(db: Case) -> None:
    (job,) = await db.seed()
    for _ in range(2):
        await cancel(db, job)
        db.now += ACTIVE
        result = await db.recover()
        if result.next_attempt_at:
            db.now = result.next_attempt_at
    assert result.job.terminal_reason_code == "UNKNOWN_OUTCOME_BUDGET_EXHAUSTED"
    (job,) = await db.seed()
    db.transport.send.side_effect = lambda _: wp.TelegramSendFailed(
        Failure.CONNECT_BEFORE_SEND.classify()
    )
    for _ in range(4):
        due = (await db.run()).next_attempt_at
        assert due
        db.now = due
    await cancel(db, job)
    db.now += ACTIVE
    exhausted = await db.recover()
    assert exhausted.job.attempt_count == 5
    assert exhausted.job.terminal_reason_code == "RETRY_BUDGET_EXHAUSTED"
    (job,) = await db.seed()
    await cancel(db, job)
    db.now += timedelta(days=1)
    expired = await db.recover()
    assert expired.job.terminal_reason_code == "DELIVERY_EXPIRED"
    assert expired.job.has_ambiguous_attempt and not expired.job.is_definite_failure


@scenario
async def test_overlapping_orphans_and_rollback(db: Case) -> None:
    group = await db.seed(6, orphan=True)
    assert not await db.runner.recover_interrupted(limit=6)
    db.now += ACTIVE
    writes = 0

    def fail(
        conn: sa.Connection,
        cursor: object,
        sql: str,
        params: object,
        context: object,
        many: bool,
    ) -> None:
        nonlocal writes
        if sql.startswith("UPDATE notification.delivery_attempts"):
            writes += 1
            if writes == 2:
                conn.exec_driver_sql("SELECT 1/0")

    event.listen(db.engine.sync_engine, "before_cursor_execute", fail)
    with pytest.raises(exc.DataError):
        await db.runner.recover_interrupted(limit=6)
    event.remove(db.engine.sync_engine, "before_cursor_execute", fail)
    for job in group:
        assert await db.load(job) == job
        assert (await db.row(job)).claim_version == 0
    barrier = asyncio.Barrier(3)

    async def recover() -> tuple[ProcessDeliveryResult, ...]:
        await barrier.wait()
        return await db.runner.recover_interrupted(limit=2)

    results = await asyncio.gather(recover(), recover(), recover())
    assert all(len(batch) == 2 for batch in results)
    assert {
        r.job.job_id
        for batch in results
        for r in batch
        if r.kind is Kind.UNKNOWN_SCHEDULED
    } == {j.job_id for j in group}


@scenario
async def test_slow_worker_after_recovery(db: Case) -> None:
    (job,) = await db.seed()
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def delayed(_: object) -> wp.TelegramSendAccepted:
        entered.set()
        await resume.wait()
        return db.accepted()

    db.transport.send.side_effect = delayed
    worker = asyncio.create_task(db.runner.run_batch(limit=1))
    await entered.wait()
    db.now += ACTIVE
    recovered = await db.recover()
    resume.set()
    assert not await worker
    assert await db.load(job) == recovered.job
    assert recovered.job.attempts[-1].outcome_code == "TELEGRAM_INTERRUPTED"


@scenario
async def test_attempt_guard_identity_and_expired_commit(db: Case) -> None:
    (job,) = await db.seed()
    (first,) = await db.claim()
    async with db.leased(first) as unit:
        assert await unit.jobs.get_by_id(job.job_id) == job
        await unit.jobs.save(
            job.record_broker_delivery_acknowledgement(acknowledged_at=db.now)
        )
        db.now += TTL
        with pytest.raises(Conflict):
            await unit.commit()
    assert await db.load(job) == job
    await cancel(db, job)
    row = await db.row(job)
    current = Lease(job.job_id, "a", row.claim_version, row.lease_expires_at)
    active = (await db.load(job)).attempts[-1].attempt_id
    verify = db.store.verify_active_attempt_lease
    assert await verify(current, active, now=db.now)
    assert not await verify(first, active, now=db.now)
    assert not await verify(current, attempt_id(), now=db.now)
    assert not await verify(replace(current, worker_id="b"), active, now=db.now)
    assert not await db.store.release_lease(current)
    db.now += ACTIVE
    await db.recover()
    async with db.leased(current) as unit:
        with pytest.raises(Conflict):
            await unit.jobs.get_by_id(job.job_id)


async def delayed_verification(db: Case, delay: timedelta) -> None:
    (job,) = await db.seed(
        offset=TTL - timedelta(days=1) if delay == TTL else timedelta()
    )
    verify = db.store.verify_active_attempt_lease

    async def delayed(
        lease: Lease, attempt_id: v.DeliveryAttemptId, *, now: datetime
    ) -> object:
        deadlines = await verify(lease, attempt_id, now=now)
        db.now += delay
        return deadlines

    with patch.object(db.store, "verify_active_attempt_lease", delayed):
        assert not await db.runner.run_batch(limit=1)
    db.transport.send.assert_not_awaited()
    row = await db.row(job)
    assert row.status == "IN_PROGRESS"
    active = (await db.load(job)).attempts[-1]
    lease = Lease(job.job_id, "a", row.claim_version, row.lease_expires_at)
    assert await verify(lease, active.attempt_id, now=db.now) is None
    assert await verify(lease, active.attempt_id, now=db.now - delay) == (
        row.lease_expires_at,
        job.accepted_at + timedelta(days=1),
    )


@scenario
async def test_job_deadline_during_verification(db: Case) -> None:
    await delayed_verification(db, TTL)


@scenario
async def test_lease_deadline_during_verification(db: Case) -> None:
    await delayed_verification(db, ACTIVE)


@scenario
async def test_acceptance_after_job_expiry(db: Case) -> None:
    (job,) = await db.seed(offset=TTL - timedelta(days=1))

    def respond(_: object) -> wp.TelegramSendAccepted:
        db.now += ACTIVE
        return db.accepted()

    db.transport.send.side_effect = respond
    assert (await db.run()).kind is Kind.ACKNOWLEDGED
    assert (await db.load(job)).acceptance_evidence


@scenario
async def test_verification_outage(db: Case) -> None:
    job, waiting = await db.seed(2)
    with patch.object(
        db.store, "verify_active_attempt_lease", side_effect=OSError("sensitive")
    ):
        with pytest.raises(
            RuntimeError, match="^Delivery lease verification failed$"
        ) as caught:
            await db.runner.run_batch(limit=2)
    assert type(caught.value).__name__ == "DeliveryLeaseVerificationError"
    assert caught.value.__context__ is None
    db.transport.send.assert_not_awaited()
    assert (await db.row(waiting)).locked_by is None
    assert (await db.row(job)).status == "IN_PROGRESS" and (
        await db.row(job)
    ).locked_by == "a"
    db.now += ACTIVE
    assert (await db.recover()).job.attempts[-1].outcome_code == "TELEGRAM_INTERRUPTED"


async def expired_active(db: Case) -> tuple[Lease, Job]:
    (job,) = await db.seed()
    await cancel(db, job)
    db.now += ACTIVE
    return Lease(job.job_id, "a", 1, db.now), await db.load(job)


@scenario
async def test_expired_active_cannot_renew(db: Case) -> None:
    lease, job = await expired_active(db)
    async with db.leased(lease) as unit:
        assert await unit.jobs.get_by_id(job.job_id) == job
        with pytest.raises(Conflict, match="Stale delivery lease"):
            await unit.jobs.save(job)


@scenario
async def test_completion_cannot_append_finished_retry(db: Case) -> None:
    lease, job = await expired_active(db)
    async with db.leased(lease) as unit:
        assert await unit.jobs.get_by_id(job.job_id) == job
        steps, result = wo.settle_send_failure(
            job,
            job.attempts[0].attempt_id,
            Failure.CONNECT_BEFORE_SEND.classify(),
            db.now,
            db.now,
        )
        for step in steps:
            await unit.jobs.save(step)
        assert result.next_attempt_at
        db.now = result.next_attempt_at
        auth = decisions.dispatch(result.job, db.now)
        assert isinstance(auth, decisions.DispatchAuthorization)
        retry = result.job.start_retry_attempt(
            attempt_id(), destination_id=DEST, started_at=db.now, authorization=auth
        )
        finished = retry.record_unknown_outcome(
            retry.attempts[-1].attempt_id,
            recorded_at=db.now,
            reason_code="TELEGRAM_INTERRUPTED",
        )
        with pytest.raises(Conflict, match="Stale delivery lease"):
            await unit.jobs.save(finished)
        await unit.commit()
    assert await db.load(job) == job


@scenario
async def test_fatal_mid_batch_cleanup_and_verification_classification(
    db: Case,
) -> None:
    # 1. Pending-stage fatal ProgrammingError releases all pending leases in PostgreSQL.
    pending_a, pending_b = await db.seed(2)
    fatal_pending = exc.ProgrammingError(
        "SELECT 1", {}, psycopg.errors.UndefinedTable("missing")
    )
    orig_factory = db.store.leased_uow_factory

    class _FailEnterUnit:
        async def __aenter__(self) -> object:
            raise fatal_pending

        async def __aexit__(self, *_args: object) -> None:
            return None

    with patch.object(
        db.store,
        "leased_uow_factory",
        side_effect=lambda *_a, **_kw: lambda: _FailEnterUnit(),
    ):
        with pytest.raises(exc.ProgrammingError):
            await db.runner.run_batch(limit=2)
    db.transport.send.assert_not_awaited()
    for job in (pending_a, pending_b):
        row = await db.row(job)
        assert row.status == "PENDING"
        assert row.locked_by is None and row.lease_expires_at is None
    # Process pending_a and pending_b cleanly so later parts claim fresh jobs only.
    assert len(await db.runner.run_batch(limit=2)) == 2

    # 2. Post-IN_PROGRESS fatal ProgrammingError retains active lease & releases pending.
    active_a, waiting_b = await db.seed(2)
    opens = 0
    fatal_outcome = exc.ProgrammingError(
        "UPDATE 1", {}, psycopg.errors.InsufficientPrivilege("denied")
    )

    class _FailOutcomeUnit:
        async def __aenter__(self) -> object:
            raise fatal_outcome

        async def __aexit__(self, *_args: object) -> None:
            return None

    def fail_third_uow(
        lease: Lease,
        *,
        clock: Callable[[], datetime],
        attempt_lease_duration: timedelta,
    ) -> Callable[[], object]:
        inner = orig_factory(
            lease, clock=clock, attempt_lease_duration=attempt_lease_duration
        )

        def open_unit() -> object:
            nonlocal opens
            opens += 1
            return _FailOutcomeUnit() if opens == 3 else inner()

        return open_unit

    with patch.object(db.store, "leased_uow_factory", side_effect=fail_third_uow):
        with pytest.raises(exc.ProgrammingError):
            await db.runner.run_batch(limit=2)
    waiting_row = await db.row(waiting_b)
    assert waiting_row.status == "PENDING"
    assert waiting_row.locked_by is None and waiting_row.lease_expires_at is None
    active_row = await db.row(active_a)
    assert active_row.status == "IN_PROGRESS" and active_row.locked_by == "a"
    db.now += ACTIVE
    recovered = await db.recover()
    assert recovered.job.job_id == active_a.job_id
    assert recovered.job.attempts[-1].outcome_code == "TELEGRAM_INTERRUPTED"
    assert recovered.next_attempt_at is not None
    db.now = recovered.next_attempt_at
    assert len(await db.runner.run_batch(limit=2)) == 2

    # 3. Lease verification classification preserves transient bool & zero cause/context.
    for injected, expected_transient in (
        (
            exc.ProgrammingError(
                "SELECT 1", {}, psycopg.errors.InsufficientPrivilege("denied")
            ),
            False,
        ),
        (
            exc.OperationalError(
                "SELECT 1", {}, psycopg.errors.DeadlockDetected("deadlock")
            ),
            True,
        ),
    ):
        db.transport.send.reset_mock()
        v_active, v_waiting = await db.seed(2)
        with patch.object(
            db.store, "verify_active_attempt_lease", side_effect=injected
        ):
            with pytest.raises(
                DeliveryLeaseVerificationError,
                match="^Delivery lease verification failed$",
            ) as caught:
                await db.runner.run_batch(limit=2)
        assert caught.value.transient is expected_transient
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
        db.transport.send.assert_not_awaited()
        w_row = await db.row(v_waiting)
        assert w_row.status == "PENDING"
        assert w_row.locked_by is None and w_row.lease_expires_at is None
        a_row = await db.row(v_active)
        assert a_row.status == "IN_PROGRESS" and a_row.locked_by == "a"
        db.now += ACTIVE
        rec = await db.recover()
        assert rec.job.job_id == v_active.job_id
        assert rec.job.attempts[-1].outcome_code == "TELEGRAM_INTERRUPTED"
        assert rec.next_attempt_at is not None
        db.now = rec.next_attempt_at
        assert len(await db.runner.run_batch(limit=2)) == 2
