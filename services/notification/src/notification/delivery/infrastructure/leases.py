"""Delivery lease identity and transaction-local write authorization."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from notification.delivery.application.ports import (
    ConcurrentNotificationUpdateError as Conflict,
)
from notification.delivery.domain import values as v
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure.tables import delivery_jobs as jobs

c = jobs.c


def deadline(now: datetime, duration: timedelta, *, subtract: bool = False) -> datetime:
    v.require_type(duration, timedelta)
    v.require(duration > timedelta(0))
    now = v.utc(now)
    try:
        return now - duration if subtract else now + duration
    except OverflowError:
        raise v.NotificationValidationError("Lease deadline out of range") from None


@dataclass(frozen=True, slots=True)
class DeliveryClaimLease:
    job_id: v.NotificationJobId
    worker_id: str
    claim_version: int
    lease_expires_at: datetime

    def __post_init__(self) -> None:
        v.require_type(self.job_id, v.NotificationJobId)
        v.require_machine_code(self.worker_id)
        v.require_positive_int(self.claim_version)
        v.require(self.claim_version < 2**63)
        object.__setattr__(self, "lease_expires_at", v.utc(self.lease_expires_at))

    def matches(self) -> sa.ColumnElement[bool]:
        return sa.and_(
            c.job_id == self.job_id.value,
            c.locked_by == self.worker_id,
            c.claim_version == self.claim_version,
        )


def is_broker_ack_only(previous: Job, job: Job) -> bool:
    ack = job.broker_delivery_acknowledged_at
    return (
        ack is not None
        and previous.broker_delivery_acknowledged_at is None
        and previous.record_broker_delivery_acknowledgement(acknowledged_at=ack) == job
    )


@dataclass
class LeaseFence:
    lease: DeliveryClaimLease
    clock: Callable[[], datetime]
    duration: timedelta
    completing_active: bool = False
    release_pending: bool = False

    def clear(self) -> None:
        self.completing_active = self.release_pending = False

    async def lock(self, session: AsyncSession) -> None:
        query = (
            sa.select(c.status, c.lease_expires_at)
            .where(self.lease.matches())
            .with_for_update()
        )
        row = (await session.execute(query)).one_or_none()
        if row is None:
            if await session.scalar(
                sa.select(c.job_id).where(c.job_id == self.lease.job_id.value)
            ):
                raise Conflict("Stale delivery lease")
            return
        self.completing_active = row.status == "IN_PROGRESS"
        if not self.completing_active and row.lease_expires_at.astimezone(UTC) <= v.utc(
            self.clock()
        ):
            raise Conflict("Stale delivery lease")

    def fenced(self, update: sa.Update) -> sa.Update:
        update = update.where(self.lease.matches())
        if self.completing_active:
            return update
        return update.where(c.lease_expires_at > v.utc(self.clock()))

    def stage(self, update: sa.Update, previous: Job, job: Job) -> sa.Update:
        update = self.fenced(update)
        active = job.status is v.DeliveryOutcome.IN_PROGRESS
        if self.completing_active and (
            active or job.attempt_count != previous.attempt_count
        ):
            raise Conflict("Stale delivery lease")
        self.release_pending = not (active or job.is_terminal)
        if active:
            expiry = max(
                self.lease.lease_expires_at, deadline(self.clock(), self.duration)
            )
            return update.values(lease_expires_at=expiry)
        if job.is_terminal:
            return update.values(locked_by=None, lease_expires_at=None)
        return update

    async def release(self, session: AsyncSession) -> None:
        if self.release_pending:
            update = self.fenced(jobs.update()).values(
                locked_by=None, lease_expires_at=None
            )
            connection = await session.connection()
            if (await connection.execute(update)).rowcount != 1:
                raise Conflict("Stale delivery lease")
