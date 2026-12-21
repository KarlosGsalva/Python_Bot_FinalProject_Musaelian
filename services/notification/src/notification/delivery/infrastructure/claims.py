"""Short PostgreSQL transactions for work allocation and interrupted attempts."""

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from notification.delivery.application import worker_outcomes as wo
from notification.delivery.application.ports import ConcurrentNotificationUpdateError
from notification.delivery.domain import values as v
from notification.delivery.domain.classification import TelegramFailure
from notification.delivery.domain.policy import policy_for
from notification.delivery.infrastructure.leases import DeliveryClaimLease as Lease
from notification.delivery.infrastructure.leases import LeaseFence, deadline
from notification.delivery.infrastructure.repository import (
    PostgresNotificationDeliveryRepository as Repository,
)
from notification.delivery.infrastructure.tables import delivery_attempts as attempts
from notification.delivery.infrastructure.tables import delivery_jobs as jobs
from notification.delivery.infrastructure.tables import due_jobs
from notification.delivery.infrastructure.uow import (
    PostgresNotificationDeliveryUnitOfWork as Unit,
)

c = jobs.c


def _limit(limit: int) -> None:
    v.require_positive_int(limit)
    v.require(limit <= 1000)


class PostgresDeliveryClaimStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        if not isinstance(sessions, async_sessionmaker):
            raise TypeError("Expected async session factory")
        self._sessions = sessions

    @asynccontextmanager
    async def _transaction(self) -> AsyncGenerator[AsyncSession]:
        session = self._sessions(autobegin=False)
        try:
            async with session.begin():
                await session.connection(
                    execution_options={"isolation_level": "READ COMMITTED"}
                )
                yield session
        finally:
            await session.close()

    def leased_uow_factory(
        self,
        lease: Lease,
        *,
        clock: Callable[[], datetime],
        attempt_lease_duration: timedelta,
    ) -> Callable[[], Unit]:
        v.require_type(lease, Lease)
        v.require(callable(clock))
        v.require_type(attempt_lease_duration, timedelta)
        v.require(attempt_lease_duration > timedelta(0))
        return lambda: Unit(
            self._sessions, fence=LeaseFence(lease, clock, attempt_lease_duration)
        )

    async def claim_due_jobs(
        self, *, worker_id: str, now: datetime, lease_duration: timedelta, limit: int
    ) -> tuple[Lease, ...]:
        v.require_machine_code(worker_id)
        _limit(limit)
        expiry = deadline(now, lease_duration)
        query = due_jobs(now, limit)
        async with self._transaction() as session:
            keys = (await session.scalars(query)).all()
            if not keys:
                return ()
            update = (
                jobs.update()
                .where(c.job_id.in_(keys))
                .values(
                    locked_by=worker_id,
                    lease_expires_at=expiry,
                    claim_version=c.claim_version + 1,
                    row_version=c.row_version + 1,
                )
                .returning(c.job_id, c.claim_version, c.lease_expires_at)
            )
            leases = {
                key: Lease(
                    v.NotificationJobId(key), worker_id, version, until.astimezone(UTC)
                )
                for key, version, until in await session.execute(update)
            }
            return tuple(leases[key] for key in keys)

    async def release_lease(self, lease: Lease) -> bool:
        v.require_type(lease, Lease)
        update = (
            jobs.update()
            .where(lease.matches(), c.status != "IN_PROGRESS")
            .values(
                locked_by=None, lease_expires_at=None, row_version=c.row_version + 1
            )
        )
        async with self._transaction() as session:
            connection = await session.connection()
            return (await connection.execute(update)).rowcount == 1

    async def verify_active_attempt_lease(
        self, lease: Lease, attempt_id: v.DeliveryAttemptId, *, now: datetime
    ) -> tuple[datetime, datetime] | None:
        v.require_type(lease, Lease)
        v.require_type(attempt_id, v.DeliveryAttemptId)
        query = (
            sa.select(c.lease_expires_at, c.accepted_at, c.category)
            .join(attempts)
            .where(
                lease.matches(),
                c.status == "IN_PROGRESS",
                c.lease_expires_at > v.utc(now),
                attempts.c.attempt_id == attempt_id.value,
                attempts.c.outcome == "IN_PROGRESS",
            )
        )
        async with self._transaction() as session:
            row = (await session.execute(query)).one_or_none()
        if row is None:
            return None
        policy = policy_for(v.NotificationCategory[row.category])
        expiry = deadline(row.accepted_at.astimezone(UTC), policy.expiry_window)
        if expiry <= now:
            return None
        return row.lease_expires_at.astimezone(UTC), expiry

    async def recover_interrupted_jobs(
        self, *, now: datetime, attempt_lease_duration: timedelta, limit: int
    ) -> tuple[wo.ProcessDeliveryResult, ...]:
        _limit(limit)
        cutoff = deadline(now, attempt_lease_duration, subtract=True)
        query = _expired(now, cutoff, limit)
        async with self._transaction() as session:
            keys = (await session.scalars(query)).all()
            if not keys:
                return ()
            # Invalidate owners under the parent locks. Repository.save checks
            # progression and both row counts before this transaction commits.
            await session.execute(
                jobs.update()
                .where(c.job_id.in_(keys))
                .values(
                    locked_by=None,
                    lease_expires_at=None,
                    claim_version=c.claim_version + 1,
                )
            )
            repo = Repository(session)
            return tuple(
                [await _recover(repo, v.NotificationJobId(key), now) for key in keys]
            )


async def _recover(
    repo: Repository, key: v.NotificationJobId, now: datetime
) -> wo.ProcessDeliveryResult:
    job = await repo.get_by_id(key)
    if job is None:
        raise ConcurrentNotificationUpdateError()
    active = job.attempts[-1]
    observed = v.at_or_after(now, active.started_at)
    _, result = wo.settle_send_failure(
        job,
        active.attempt_id,
        TelegramFailure.INTERRUPTED.classify(),
        observed,
        max(observed, v.utc(job.updated_at)),
    )
    await repo.save(result.job)
    return result


def _expired(now: datetime, cutoff: datetime, limit: int) -> sa.Select[UUID]:
    age = sa.func.coalesce(c.lease_expires_at, c.updated_at)
    return (
        sa.select(c.job_id)
        .where(
            c.status == "IN_PROGRESS",
            sa.or_(
                c.lease_expires_at <= now,
                sa.and_(c.lease_expires_at.is_(None), c.updated_at <= cutoff),
            ),
        )
        .order_by(age, c.job_id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
