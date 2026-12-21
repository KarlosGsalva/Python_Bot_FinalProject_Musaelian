"""Transactional delivery snapshots backed by PostgreSQL."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Never

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from notification.delivery.application import ports
from notification.delivery.domain import values as v
from notification.delivery.domain.attempt import DeliveryAttemptRecord as Attempt
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure import mapping, tables, validation
from notification.delivery.infrastructure.errors import constraint, translate
from notification.delivery.infrastructure.leases import LeaseFence, is_broker_ack_only
from notification.delivery.infrastructure.tables import delivery_attempts as attempts
from notification.delivery.infrastructure.tables import delivery_jobs as jobs


class PostgresNotificationDeliveryRepository:
    def __init__(self, session: AsyncSession, fence: LeaseFence | None = None) -> None:
        self._session = session
        self._active = True
        self._fence = fence
        self._snapshots: dict[v.NotificationJobId, tuple[int, Job]] = {}
        self._staged_by_source: dict[v.SourceEventId, v.NotificationJobId] = {}

    def clear(self) -> None:
        if self._fence:
            self._fence.clear()
        self._snapshots.clear()
        self._staged_by_source.clear()

    def deactivate(self) -> None:
        self._active = False
        self.clear()

    def _guard(self) -> None:
        if not self._active:
            raise RuntimeError("Unit of work is not active")

    async def _ensure_transaction(self) -> None:
        if not self._session.in_transaction():
            await self.begin()

    async def begin(self) -> None:
        self._guard()
        self.clear()
        try:
            await self._session.begin()
            await self._session.connection(
                execution_options={"isolation_level": "READ COMMITTED"}
            )
        except BaseException:
            await self.rollback()
            raise

    def _remember(self, version: int, job: Job) -> Job:
        self._snapshots[job.job_id] = (version, job)
        self._staged_by_source[job.intent.source_event_id] = job.job_id
        return job

    async def _authorize(self, key: v.NotificationJobId | None = None) -> None:
        self._guard()
        if self._fence and key != self._fence.lease.job_id:
            await self.rollback()
            raise ports.ConcurrentNotificationUpdateError("Stale delivery lease")

    async def get_by_id(self, job_id: v.NotificationJobId) -> Job | None:
        await self._authorize(job_id)
        v.require_type(job_id, v.NotificationJobId)
        await self._ensure_transaction()
        if job_id in self._snapshots:
            return self._snapshots[job_id][1]
        return await self._load(jobs.c.job_id == job_id.value)

    async def get_by_source_event_id(
        self, source_event_id: v.SourceEventId
    ) -> Job | None:
        await self._authorize()
        v.require_type(source_event_id, v.SourceEventId)
        await self._ensure_transaction()
        if key := self._staged_by_source.get(source_event_id):
            return self._snapshots[key][1]
        return await self._load(jobs.c.source_event_id == source_event_id.value)

    async def _load(self, condition: sa.ColumnElement[bool]) -> Job | None:
        if self._fence:
            try:
                await self._fence.lock(self._session)
            except BaseException:
                await self.rollback()
                raise
            condition = self._fence.lease.matches()
        query = tables.AGGREGATE.where(condition)
        rows = (await self._session.execute(query)).mappings().all()
        if not rows:
            return None
        version, job = mapping.restore_job([dict(row) for row in rows])
        if (
            job.job_id in self._snapshots
            or job.intent.source_event_id in self._staged_by_source
        ):
            raise ports.ConcurrentNotificationUpdateError()
        return self._remember(version, job)

    async def rollback(self) -> None:
        self._guard()
        self.clear()
        if self._session.in_transaction():
            await self._session.rollback()

    @asynccontextmanager
    async def _stage(self, job: Job) -> AsyncGenerator[list[mapping.Parameters]]:
        self._guard()
        try:
            v.require_type(job, Job)
            mapping.job_insert_values(job)
            records = [
                mapping.attempt_insert_values(job.job_id, a) for a in job.attempts
            ]
            await self._ensure_transaction()
            yield records
        except BaseException as error:
            await self.rollback()
            if isinstance(error, IntegrityError):
                raise translate(error) from None
            raise

    async def _exists(self, condition: sa.ColumnElement[bool]) -> bool:
        query = sa.select(1).select_from(jobs).where(condition)
        return bool(await self._session.scalar(query))

    async def add(self, job: Job) -> None:
        async with self._stage(job) as records:
            await self._authorize()
            source = job.intent.source_event_id
            match = jobs.c.source_event_id == source.value
            if source in self._staged_by_source or await self._exists(match):
                raise ports.DuplicateSourceEventError()
            if job.job_id in self._snapshots:
                raise ports.ConcurrentNotificationUpdateError()
            try:
                async with self._session.begin_nested():
                    await self._session.execute(
                        jobs.insert(),
                        mapping.job_insert_values(job) | {"row_version": 1},
                    )
                    if records:
                        await self._session.execute(attempts.insert(), records)
            except IntegrityError as error:
                if constraint(error) == "delivery_jobs_pkey" and await self._exists(
                    match
                ):
                    raise ports.DuplicateSourceEventError() from None
                raise
            self._remember(1, job)

    async def _reject(self, key: v.NotificationJobId) -> Never:
        if await self._exists(jobs.c.job_id == key.value):
            raise ports.ConcurrentNotificationUpdateError()
        raise ports.NotificationJobNotFoundError()

    async def save(self, job: Job) -> None:
        async with self._stage(job) as records:
            await self._authorize(job.job_id)
            snapshot = self._snapshots.get(job.job_id)
            if snapshot is None:
                await self._reject(job.job_id)
            version, previous = snapshot
            validation.validate_progression(previous, job)
            update = (
                jobs.update()
                .where(jobs.c.job_id == job.job_id.value, jobs.c.row_version == version)
                .values(mapping.job_update_values(job))
                .values(row_version=jobs.c.row_version + 1)
            )
            if self._fence:
                update = self._fence.stage(update, previous, job)
            elif not is_broker_ack_only(previous, job):
                update = update.where(jobs.c.locked_by.is_(None))
            connection = await self._session.connection()
            if (await connection.execute(update)).rowcount != 1:
                await self._reject(job.job_id)
            count = len(previous.attempts)
            if count and previous.attempts[-1] != job.attempts[count - 1]:
                await self._finish(job.job_id, job.attempts[count - 1])
            if records[count:]:
                await self._session.execute(attempts.insert(), records[count:])
            self._remember(version + 1, job)

    async def _finish(self, key: v.NotificationJobId, attempt: Attempt) -> None:
        update = tables.FINISH_ACTIVE.values(mapping.attempt_completion_values(attempt))
        params = {"active_id": attempt.attempt_id.value, "parent_id": key.value}
        connection = await self._session.connection()
        if (await connection.execute(update, params)).rowcount != 1:
            raise ports.ConcurrentNotificationUpdateError()
