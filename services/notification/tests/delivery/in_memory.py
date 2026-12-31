"""Shared immutable job snapshots with independent async transactions."""

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise
from types import TracebackType
from typing import Self

from notification.delivery.application import ports
from notification.delivery.domain import values as v
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.domain.policy import policy_for
from notification.delivery.domain.return_outcomes import (
    ReturnOutcomeIntent,
    derive_attempt_return_outcome,
)


async def noop() -> None:
    pass


type Hook = Callable[[], Awaitable[None]]


@dataclass
class Store:
    by_job_id: dict[v.NotificationJobId, Job] = field(default_factory=dict)
    by_source_event_id: dict[v.SourceEventId, Job] = field(default_factory=dict)
    attempt_ids: set[v.DeliveryAttemptId] = field(default_factory=set)
    return_outcomes_by_event_id: dict[v.ReturnOutcomeEventId, ReturnOutcomeIntent] = (
        field(default_factory=dict)
    )
    return_outcomes_by_attempt_id: dict[v.DeliveryAttemptId, ReturnOutcomeIntent] = (
        field(default_factory=dict)
    )
    before_return_outcome_add: Hook = noop
    before_add: Hook = noop
    before_save: Hook = noop
    before_commit: Hook = noop
    after_commit: Hook = noop

    def session(self) -> InMemoryNotificationDeliveryUnitOfWork:
        return InMemoryNotificationDeliveryUnitOfWork(self)

    def legacy_session(self) -> LegacyUnitOfWork:
        return LegacyUnitOfWork(self)


class LegacyUnitOfWork:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.pending: dict[v.NotificationJobId, Job] = {}
        self.steps: dict[v.NotificationJobId, list[Job]] = {}
        self.observed: dict[v.NotificationJobId, Job] = {}
        self.active = False
        self.pending_return_outcomes: list[ReturnOutcomeIntent] = []

    @property
    def jobs(self) -> Self:
        assert self.active
        return self

    async def __aenter__(self) -> Self:
        assert not self.active
        self.active = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.rollback()
        self.active = False

    async def rollback(self) -> None:
        self.pending_return_outcomes.clear()
        self.pending.clear()
        self.steps.clear()
        self.observed.clear()

    async def get_by_id(self, job_id: v.NotificationJobId) -> Job | None:
        assert self.active
        if job_id in self.pending:
            return self.pending[job_id]
        current = self.store.by_job_id.get(job_id)
        if current is None:
            return None
        return self.observed.setdefault(job_id, current)

    async def get_by_source_event_id(
        self, source_event_id: v.SourceEventId
    ) -> Job | None:
        assert self.active
        for job in self.pending.values():
            if job.intent.source_event_id == source_event_id:
                return job
        current = self.store.by_source_event_id.get(source_event_id)
        if current is None:
            return None
        for snapshots in (self.pending, self.observed):
            local = snapshots.get(current.job_id)
            if local is not None:
                ensure(local.intent.source_event_id == source_event_id)
        return await self.get_by_id(current.job_id)

    @asynccontextmanager
    async def staging(self) -> AsyncGenerator[None]:
        assert self.active
        try:
            yield
        except BaseException:
            await self.rollback()
            raise

    async def add(self, job: Job) -> None:
        async with self.staging():
            await self.store.before_add()
            if await self.get_by_source_event_id(job.intent.source_event_id):
                raise ports.DuplicateSourceEventError
            if job.job_id in self.pending or job.job_id in self.store.by_job_id:
                raise ports.ConcurrentNotificationUpdateError
            self.check_ids(job)
            self.pending[job.job_id] = job

    async def save(self, job: Job) -> None:
        async with self.staging():
            await self.store.before_save()
            old = self.observed.get(job.job_id)
            previous = self.pending.get(job.job_id, old)
            if previous is None and job.job_id not in self.store.by_job_id:
                raise ports.NotificationJobNotFoundError
            ensure(old is self.store.by_job_id.get(job.job_id) and previous is not None)
            assert previous is not None
            validate(previous, job)
            self.check_ids(job)
            self.pending[job.job_id] = job
            self.steps.setdefault(job.job_id, []).append(job)

    async def commit(self) -> None:
        assert self.active
        try:
            await self.store.before_commit()
            self.publish()
        finally:
            await self.rollback()
        await self.store.after_commit()

    def publish(self) -> None:
        for job in self.pending.values():
            if (
                job.job_id not in self.observed
                and job.intent.source_event_id in self.store.by_source_event_id
            ):
                raise ports.DuplicateSourceEventError
        for key, job in self.pending.items():
            old = self.observed.get(key)
            ensure(old is self.store.by_job_id.get(key))
            if old is not None:
                for previous, current in pairwise((old, *self.steps[key])):
                    validate(previous, current)
            self.check_ids(job)
        for i, intent in enumerate(self.pending_return_outcomes):
            self.check_outcome(intent, self.pending_return_outcomes[:i])
        for intent in self.pending_return_outcomes:
            self.store.return_outcomes_by_event_id[intent.outcome_event_id] = intent
            self.store.return_outcomes_by_attempt_id[intent.attempt_id] = intent
        for job in self.pending.values():
            self.store.by_job_id[job.job_id] = job
            self.store.by_source_event_id[job.intent.source_event_id] = job
            self.store.attempt_ids.update(a.attempt_id for a in job.attempts)

    def check_outcome(
        self, intent: ReturnOutcomeIntent, prior: list[ReturnOutcomeIntent]
    ) -> None:
        if intent.outcome_event_id in self.store.return_outcomes_by_event_id or any(
            x.outcome_event_id == intent.outcome_event_id for x in prior
        ):
            raise ports.DuplicateReturnOutcomeEventError
        ensure(intent.attempt_id not in self.store.return_outcomes_by_attempt_id)
        ensure(all(x.attempt_id != intent.attempt_id for x in prior))
        job = self.pending.get(
            intent.delivery_job_id, self.store.by_job_id.get(intent.delivery_job_id)
        )
        if job is None or not job.attempts or job.attempts[-1].completed_at is None:
            raise ports.ConcurrentNotificationUpdateError
        ensure(
            intent
            == derive_attempt_return_outcome(
                job, job.attempts[-1], intent.outcome_event_id
            )
        )

    def check_ids(self, job: Job) -> None:
        old = self.observed.get(job.job_id)
        known = {a.attempt_id for a in old.attempts} if old else set()
        added = {a.attempt_id for a in job.attempts} - known
        ensure(added.isdisjoint(self.store.attempt_ids))
        for key, other in self.pending.items():
            if key != job.job_id:
                ensure(added.isdisjoint(a.attempt_id for a in other.attempts))


class OutcomeRepository:
    def __init__(self, uow: LegacyUnitOfWork) -> None:
        self.uow = uow

    async def add(self, intent: ReturnOutcomeIntent) -> None:
        async with self.uow.staging():
            v.require_type(intent, ReturnOutcomeIntent)
            await self.uow.store.before_return_outcome_add()
            self.uow.check_outcome(intent, self.uow.pending_return_outcomes)
            self.uow.pending_return_outcomes.append(intent)


class InMemoryNotificationDeliveryUnitOfWork(LegacyUnitOfWork):
    @property
    def return_outcomes(self) -> OutcomeRepository:
        assert self.active
        return OutcomeRepository(self)


def ensure(valid: bool) -> None:
    if not valid:
        raise ports.ConcurrentNotificationUpdateError("Invalid delivery update")


def validate(old: Job, new: Job) -> None:
    ensure(old.intent == new.intent and old.accepted_at == new.accepted_at)
    ensure(v.utc(new.updated_at) >= v.utc(old.updated_at))
    ack = new.broker_delivery_acknowledged_at
    if old.has_broker_delivery_acknowledgement:
        ensure(ack == old.broker_delivery_acknowledged_at)
    if old.is_terminal:
        expected = old
        if ack is not None and not old.has_broker_delivery_acknowledgement:
            expected = old.record_broker_delivery_acknowledgement(acknowledged_at=ack)
        ensure(new == expected)
        return
    ensure(new.attempt_count >= old.attempt_count)
    for before, after in zip(old.attempts, new.attempts, strict=False):
        if before.outcome is v.DeliveryOutcome.IN_PROGRESS:
            ensure(
                before.attempt_id == after.attempt_id
                and before.attempt_number == after.attempt_number
            )
            ensure(
                before.channel == after.channel
                and before.destination_id == after.destination_id
            )
            ensure(before.started_at == after.started_at)
        else:
            ensure(before == after)
    validate_schedule(old, new)


def validate_schedule(old: Job, new: Job) -> None:
    if new.attempt_count > old.attempt_count:
        floor = max(old.next_attempt_at or old.accepted_at, v.utc(old.updated_at))
        ensure(new.attempts[old.attempt_count].started_at >= floor)
        return
    if new.consecutive_revalidation_deferrals > old.consecutive_revalidation_deferrals:
        validate_deferrals(old, new)
    if not new.is_terminal:
        ensure(
            new.consecutive_revalidation_deferrals
            >= old.consecutive_revalidation_deferrals
        )
        for previous, current in (
            (old.next_attempt_at, new.next_attempt_at),
            (old.deferral_until, new.deferral_until),
        ):
            if previous is not None:
                ensure(current is not None and current >= previous)


def earliest_due(old: Job, new: Job) -> datetime:
    activity = v.utc(old.updated_at)
    if old.next_attempt_at is not None:
        return max(old.next_attempt_at, activity)
    if not old.attempts:
        return max(old.accepted_at, activity)
    last = old.attempts[-1]
    if last.completed_at is None:
        last = new.attempts[old.attempt_count - 1]
    ensure(last.completed_at is not None)
    return max(v.utc(last.completed_at) + new.retry_delay(last), activity)


def validate_deferrals(old: Job, new: Job) -> None:
    anchor = earliest_due(old, new)
    delays = policy_for(old.intent.category).revalidation_deferral_delays[
        old.consecutive_revalidation_deferrals : new.consecutive_revalidation_deferrals
    ]
    earliest_record = anchor + sum(delays[:-1], timedelta(0))
    if new.is_terminal:
        ensure(
            new.terminated_at is not None
            and v.utc(new.terminated_at) >= earliest_record
        )
        return
    ensure(v.utc(new.updated_at) >= earliest_record)
    ensure(
        new.deferral_until is not None
        and v.utc(new.deferral_until) >= earliest_record + delays[-1]
    )
    ensure(
        new.next_attempt_at is not None
        and v.utc(new.next_attempt_at) >= v.utc(new.deferral_until)
    )
