import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from runpy import run_path
from typing import Any, Protocol
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from notification.delivery.application import ports
from notification.delivery.application.acceptance import (
    AcceptNotificationIntentResult as Result,
)
from notification.delivery.application.acceptance import (
    NotificationDeliveryAcceptanceService as Service,
)
from notification.delivery.domain import decisions
from notification.delivery.domain import values as v
from notification.delivery.domain.classification import RevalidationFailure
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job

# Pytest importlib mode leaves test helpers off sys.path.
Store = run_path(str(Path(__file__).with_name("in_memory.py")))["Store"]

NOW = datetime(2026, 12, 20, tzinfo=UTC)
LATER = NOW + timedelta(seconds=1)
ID = v.NotificationJobId(UUID(int=4))
OTHER = v.NotificationJobId(UUID(int=5))
APPROVED = v.NotificationCategory.LISTING_MODERATION_APPROVED
REJECTED = v.NotificationCategory.LISTING_MODERATION_REJECTED
INTENT = v.LogicalNotificationIntent(
    v.SourceEventId(UUID(int=1)),
    APPROVED.value,
    APPROVED,
    v.RecipientUserId(UUID(int=2)),
    v.TargetEntityId(UUID(int=3)),
    1,
    NOW,
)
SECOND = replace(INTENT, source_event_id=v.SourceEventId(UUID(int=6)))
JOB = Job(ID, INTENT, NOW)


class SessionFactory(Protocol):
    def session(self) -> ports.NotificationDeliveryUnitOfWork: ...


def service(store: SessionFactory, key: v.NotificationJobId = ID) -> Service:
    return Service(store.session, clock=lambda: NOW, job_id_factory=lambda: key)


@pytest.mark.parametrize("category", list(v.NotificationCategory))
def test_distinct(category: v.NotificationCategory) -> None:
    store = Store()
    for key, event in ((ID, INTENT), (OTHER, SECOND)):
        intent = replace(event, category=category, source_event_type=category.value)
        result = asyncio.run(service(store, key).accept_intent(intent))
        assert result == Result(Job(key, intent, NOW), True)
        assert store.by_job_id[key] is result.job
        assert not result.job.is_telegram_acknowledged
        assert result.job.broker_delivery_acknowledged_at is None
        assert result.job.attempts == ()
        assert result.job.status is v.DeliveryOutcome.PENDING


ATT = v.DeliveryAttemptId(UUID(int=7))
DEST = v.TelegramDestinationId(8)
ACTIVE = JOB.start_attempt(ATT, destination_id=DEST, started_at=NOW)
ACK = ACTIVE.record_telegram_acknowledgement(
    ATT, telegram_message_id=v.TelegramMessageId(9), acknowledged_at=LATER
)
FAILED = ACTIVE.record_recoverable_failure(ATT, failed_at=LATER, error_code="timeout")
UNKNOWN = ACTIVE.record_unknown_outcome(ATT, recorded_at=LATER, reason_code="timeout")
TERMINATED = JOB.terminate(terminated_at=LATER, reason_code="expired")
SUPPRESSED = JOB.suppress(suppressed_at=LATER, reason_code="denied")
BROKER = JOB.record_broker_delivery_acknowledgement(acknowledged_at=LATER)


async def seed(store: SessionFactory, job: Job) -> None:
    async with store.session() as uow:
        await uow.jobs.add(job)
        await uow.commit()


def replay(job: Job, intent: v.LogicalNotificationIntent) -> Result:
    store = Store()
    asyncio.run(seed(store, job))
    forbidden = Mock(side_effect=AssertionError)
    store.before_add = store.before_save = store.before_commit = forbidden
    try:
        return asyncio.run(
            Service(
                store.session, clock=forbidden, job_id_factory=forbidden
            ).accept_intent(intent)
        )
    finally:
        assert (
            store.by_job_id[ID]
            is store.by_source_event_id[INTENT.source_event_id]
            is job
        )


@pytest.mark.parametrize(
    "job", [JOB, ACTIVE, ACK, FAILED, UNKNOWN, TERMINATED, SUPPRESSED, BROKER]
)
def test_duplicate(job: Job) -> None:
    result = replay(job, INTENT)
    assert result.job is job and result.created is False


CONFLICT = replace(INTENT, content_version=2)


@pytest.mark.parametrize(
    "intent",
    [
        CONFLICT,
        replace(INTENT, category=REJECTED, source_event_type=REJECTED.value),
        replace(INTENT, recipient_user_id=v.RecipientUserId(UUID(int=20))),
        replace(INTENT, target_entity_id=v.TargetEntityId(UUID(int=21))),
        replace(INTENT, occurred_at=LATER),
        replace(INTENT, correlation_id="private"),
    ],
)
def test_conflict(intent: v.LogicalNotificationIntent) -> None:
    with pytest.raises(
        ports.ConflictingNotificationIntentError,
        match="^Conflicting notification intent$",
    ):
        replay(ACK, intent)


@pytest.mark.parametrize("hook", ["before_add", "before_commit"])
@pytest.mark.parametrize(
    ("event", "key"), [(INTENT, OTHER), (INTENT, ID), (CONFLICT, OTHER), (SECOND, ID)]
)
def test_races(
    hook: str, event: v.LogicalNotificationIntent, key: v.NotificationJobId
) -> None:
    async def race() -> None:
        store = Store()
        ready, release = asyncio.Event(), asyncio.Event()

        async def pause() -> None:
            ready.set()
            await release.wait()

        setattr(store, hook, pause)
        loser = asyncio.create_task(service(store, key).accept_intent(event))
        await ready.wait()
        setattr(store, hook, AsyncMock())
        winner = await service(store).accept_intent(INTENT)
        assert winner.created
        release.set()
        if event == INTENT:
            result = await loser
            assert not result.created and result.job is winner.job
        else:
            error = (
                ports.ConcurrentNotificationUpdateError
                if event == SECOND
                else ports.ConflictingNotificationIntentError
            )
            with pytest.raises(error):
                await loser
        assert store.by_job_id == {ID: JOB}
        assert store.by_source_event_id == {INTENT.source_event_id: JOB}

    asyncio.run(race())


@pytest.mark.parametrize("origin", ["lookup", "clock", "factory"])
def test_unrelated_duplicate(origin: str) -> None:
    store = Store()
    session = store.session()
    error = ports.DuplicateSourceEventError()
    broken = Mock(side_effect=error)
    if origin == "lookup":
        session.get_by_source_event_id = AsyncMock(side_effect=error)
    factory = Mock(return_value=session)
    svc = Service(
        factory,
        clock=broken if origin == "clock" else lambda: NOW,
        job_id_factory=broken if origin == "factory" else lambda: ID,
    )
    with pytest.raises(ports.DuplicateSourceEventError):
        asyncio.run(svc.accept_intent(INTENT))
    factory.assert_called_once()
    assert not session.active


@pytest.mark.parametrize("before", [True, False])
def test_response_loss(before: bool) -> None:
    store = Store()
    hook = "before_commit" if before else "after_commit"
    setattr(store, hook, AsyncMock(side_effect=OSError))
    with pytest.raises(OSError):
        asyncio.run(service(store).accept_intent(INTENT))
    assert store.by_job_id == ({} if before else {ID: JOB})
    assert len(store.by_source_event_id) == int(not before)
    setattr(store, hook, AsyncMock())
    result = asyncio.run(service(store, OTHER).accept_intent(INTENT))
    assert result.created is before
    assert result.job.job_id == (OTHER if before else ID)
    assert len(store.by_job_id) == 1


def test_failure_clears_staging() -> None:
    async def check() -> None:
        async with Store(before_commit=AsyncMock(side_effect=OSError)).session() as uow:
            await uow.add(JOB)
            with pytest.raises(OSError):
                await uow.commit()
            assert not uow.pending

    asyncio.run(check())


def test_guards() -> None:
    invalid = Mock(return_value="private")
    for index in range(3):
        args: list[Any] = [invalid] * 3
        args[index] = None
        with pytest.raises(v.NotificationValidationError):
            Service(args[0], clock=args[1], job_id_factory=args[2])
    svc = Service(invalid, clock=invalid, job_id_factory=invalid)
    with pytest.raises(v.NotificationValidationError):
        asyncio.run(svc.accept_intent(invalid()))
    invalid.assert_called_once()
    for job, created in [(invalid(), True), (JOB, invalid())]:
        with pytest.raises(v.NotificationValidationError):
            Result(job, created)


def test_invalid_factories() -> None:
    store = Store()
    broken = Mock(return_value="private")
    svc = Service(store.session, clock=broken, job_id_factory=broken)
    with pytest.raises(v.NotificationValidationError):
        asyncio.run(svc.accept_intent(INTENT))
    broken.assert_called_once()
    for at in (NOW.replace(tzinfo=None), NOW.astimezone(timezone(timedelta(hours=2)))):
        svc = Service(
            store.session, clock=Mock(return_value=at), job_id_factory=lambda: ID
        )
        with pytest.raises(v.NotificationValidationError):
            asyncio.run(svc.accept_intent(INTENT))
    assert not store.by_job_id


def test_missing_winner() -> None:
    store = Store(before_add=AsyncMock(side_effect=ports.DuplicateSourceEventError))
    factory = Mock(side_effect=store.session)
    with pytest.raises(ports.ConcurrentNotificationUpdateError):
        asyncio.run(
            Service(
                factory, clock=lambda: NOW, job_id_factory=lambda: ID
            ).accept_intent(INTENT)
        )
    assert factory.call_count == 2 and not store.by_job_id


@pytest.mark.parametrize("job", [JOB, ACK, TERMINATED, SUPPRESSED])
def test_broker(job: Job) -> None:
    async def check() -> None:
        store = Store()
        await seed(store, job)
        svc = service(store)
        updated = await svc.record_broker_acknowledgement(ID, acknowledged_at=LATER)
        assert updated == replace(
            job, broker_delivery_acknowledged_at=LATER, updated_at=LATER
        )
        assert updated.is_telegram_acknowledged == job.is_telegram_acknowledged
        store.before_save = store.before_commit = AsyncMock(side_effect=AssertionError)
        same = LATER.astimezone(timezone(timedelta(0), "zero"))
        assert (
            await svc.record_broker_acknowledgement(ID, acknowledged_at=same) is updated
        )
        with pytest.raises(v.NotificationStateError):
            await svc.record_broker_acknowledgement(ID)
        with pytest.raises(v.NotificationValidationError):
            await svc.record_broker_acknowledgement(
                ID, acknowledged_at=NOW - timedelta(seconds=1)
            )
        assert (await svc.accept_intent(INTENT)).job is updated
        with pytest.raises(ports.NotificationJobNotFoundError):
            await svc.record_broker_acknowledgement(OTHER)

    asyncio.run(check())


@pytest.mark.parametrize("hook", ["before_save", "before_commit"])
def test_stale_ack(hook: str) -> None:
    async def race() -> None:
        store = Store()
        await seed(store, JOB)
        ready, release = asyncio.Event(), asyncio.Event()

        async def pause() -> None:
            ready.set()
            await release.wait()

        setattr(store, hook, pause)
        svc = service(store)
        stale = asyncio.create_task(svc.record_broker_acknowledgement(ID))
        await ready.wait()
        setattr(store, hook, AsyncMock())
        await svc.record_broker_acknowledgement(ID, acknowledged_at=LATER)
        release.set()
        with pytest.raises(ports.ConcurrentNotificationUpdateError):
            await stale
        assert store.by_job_id[ID] == BROKER

    asyncio.run(race())


DUE = NOW + timedelta(minutes=10)
SCHEDULED = FAILED.schedule_retry(next_attempt_at=DUE, recorded_at=LATER)
LIMIT = RevalidationFailure.RATE_LIMITED.classify(timedelta(minutes=5))
DEFERRED = JOB.record_revalidation_deferral(
    recorded_at=NOW,
    next_attempt_at=DUE,
    deferral_count=1,
    failure=LIMIT,
    decision=decisions.evaluate_revalidation(JOB, NOW, LIMIT),
)
NEW_ATT = v.DeliveryAttemptId(UUID(int=10))
OTHER_JOB = Job(OTHER, SECOND, NOW)
COLLISION = OTHER_JOB.start_attempt(ATT, destination_id=DEST, started_at=NOW)


def test_forward() -> None:
    authorization = decisions.dispatch(SCHEDULED, DUE)
    assert isinstance(authorization, decisions.DispatchAuthorization)
    retry = SCHEDULED.start_retry_attempt(
        NEW_ATT, destination_id=DEST, started_at=DUE, authorization=authorization
    )

    async def progress(steps: tuple[Job, ...]) -> None:
        store = Store()
        await seed(store, JOB)
        for step in steps:
            async with store.session() as uow:
                await uow.get_by_id(ID)
                await uow.save(step)
                await uow.commit()
                assert (
                    store.by_job_id[ID]
                    is store.by_source_event_id[INTENT.source_event_id]
                    is step
                )
                assert store.attempt_ids == {a.attempt_id for a in step.attempts}

    for steps in [
        (ACTIVE, FAILED, SCHEDULED, retry),
        (DEFERRED, DEFERRED.start_attempt(ATT, destination_id=DEST, started_at=DUE)),
        (SUPPRESSED,),
        (TERMINATED,),
        (ACTIVE, ACK),
    ]:
        asyncio.run(progress(steps))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (JOB, replace(JOB, intent=CONFLICT)),
        (JOB, replace(JOB, accepted_at=NOW - timedelta(seconds=1))),
        (ACTIVE, JOB),
        (ACTIVE, JOB.start_attempt(NEW_ATT, destination_id=DEST, started_at=NOW)),
        (
            ACTIVE,
            JOB.start_attempt(
                ATT, destination_id=v.TelegramDestinationId(77), started_at=NOW
            ),
        ),
        (ACTIVE, JOB.start_attempt(ATT, destination_id=DEST, started_at=LATER)),
        (FAILED, replace(JOB, updated_at=LATER)),
        (FAILED, UNKNOWN),
        (BROKER, replace(JOB, updated_at=LATER)),
        (BROKER, replace(BROKER, broker_delivery_acknowledged_at=NOW)),
        (
            ACK,
            ACTIVE.record_telegram_acknowledgement(
                ATT, telegram_message_id=v.TelegramMessageId(88), acknowledged_at=LATER
            ),
        ),
        (TERMINATED, SUPPRESSED),
        (SUPPRESSED, replace(SUPPRESSED, terminal_reason_code="other")),
        (TERMINATED, replace(TERMINATED, terminated_at=NOW)),
        (SUPPRESSED, replace(SUPPRESSED, suppressed_at=NOW)),
        (replace(JOB, updated_at=LATER), JOB),
        (SCHEDULED, FAILED),
        (SCHEDULED, replace(SCHEDULED, next_attempt_at=DUE - timedelta(seconds=1))),
        (DEFERRED, replace(DEFERRED, deferral_until=NOW + timedelta(minutes=4))),
        (DEFERRED, ACTIVE),
    ],
)
def test_invalid_snapshot(old: Job, new: Job) -> None:
    async def check() -> None:
        store = Store()
        await seed(store, old)
        with pytest.raises(ports.ConcurrentNotificationUpdateError):
            async with store.session() as uow:
                await uow.get_by_id(ID)
                await uow.save(new)
                await uow.commit()
        assert store.by_job_id[ID] is old

    asyncio.run(check())


@pytest.mark.parametrize(
    "second",
    [ACTIVE, replace(ACTIVE, job_id=OTHER), replace(JOB, intent=SECOND), COLLISION],
)
@pytest.mark.parametrize("committed", [True, False])
def test_collisions(second: Job, committed: bool) -> None:
    async def check() -> None:
        store = Store()
        error = (
            ports.DuplicateSourceEventError
            if second.intent == INTENT
            else ports.ConcurrentNotificationUpdateError
        )
        with pytest.raises(error):
            async with store.session() as uow:
                await uow.add(ACTIVE)
                if committed:
                    await uow.commit()
                await uow.add(second)
                await uow.commit()
        assert store.by_job_id == ({ID: ACTIVE} if committed else {})
        assert store.attempt_ids == ({ATT} if committed else set())
        assert len(store.by_source_event_id) == int(committed)

    asyncio.run(check())


def test_atomic_commit() -> None:
    async def check() -> None:
        store = Store()
        with pytest.raises(ports.NotificationJobNotFoundError):
            async with store.session() as uow:
                await uow.save(ACTIVE)
        await seed(store, OTHER_JOB)
        async with store.session() as uow:
            await uow.get_by_id(OTHER)
            await uow.add(JOB)
            await uow.save(COLLISION)
            third = replace(
                ACTIVE,
                job_id=v.NotificationJobId(UUID(int=11)),
                intent=replace(INTENT, source_event_id=v.SourceEventId(UUID(int=12))),
            )
            await seed(store, third)
            with pytest.raises(ports.ConcurrentNotificationUpdateError):
                await uow.commit()
            assert not uow.pending
            assert store.by_job_id == {OTHER: OTHER_JOB, third.job_id: third}
            assert store.by_source_event_id == {
                SECOND.source_event_id: OTHER_JOB,
                third.intent.source_event_id: third,
            }
            assert store.attempt_ids == {ATT}

    asyncio.run(check())


def test_schedule_replay() -> None:
    for job in (SCHEDULED, DEFERRED):
        assert replay(job, INTENT).job is job


def test_ack_inputs_before_session() -> None:
    forbidden = Mock(side_effect=AssertionError)
    svc = Service(forbidden, clock=forbidden, job_id_factory=forbidden)
    with pytest.raises(v.NotificationValidationError):
        asyncio.run(svc.record_broker_acknowledgement(Mock()()))
    with pytest.raises(v.NotificationValidationError):
        asyncio.run(
            svc.record_broker_acknowledgement(
                ID, acknowledged_at=NOW.replace(tzinfo=None)
            )
        )
    forbidden.assert_not_called()


def test_caught_staging_error_discards_batch() -> None:
    async def check() -> None:
        store = Store()
        async with store.session() as uow:
            await uow.add(ACTIVE)
            with pytest.raises(ports.ConcurrentNotificationUpdateError):
                await uow.add(COLLISION)
            await uow.commit()
        assert (
            not store.by_job_id
            and not store.by_source_event_id
            and not store.attempt_ids
        )

    asyncio.run(check())


def test_lookup_rejects_staged_job_for_another_source_event() -> None:
    async def check() -> None:
        store = Store()
        winner = replace(JOB, intent=SECOND)
        async with store.session() as first:
            await first.jobs.add(JOB)
            await seed(store, winner)
            with pytest.raises(ports.ConcurrentNotificationUpdateError):
                await first.jobs.get_by_source_event_id(SECOND.source_event_id)
        assert store.by_job_id == {ID: winner}
        assert store.by_source_event_id == {SECOND.source_event_id: winner}
        assert not store.attempt_ids

    asyncio.run(check())


def defer(job: Job, at: datetime, provider_delay: timedelta) -> Job:
    failure = RevalidationFailure.RATE_LIMITED.classify(provider_delay)
    decision = decisions.evaluate_revalidation(job, at, failure)
    assert decision.next_attempt_at is not None
    return job.record_revalidation_deferral(
        recorded_at=at,
        next_attempt_at=decision.next_attempt_at,
        deferral_count=decision.deferral_count,
        failure=failure,
        decision=decision,
    )


EARLY = NOW + timedelta(minutes=90)
COOLDOWN = NOW + timedelta(hours=2)
FIRST = defer(JOB, NOW, timedelta(hours=2))
NEXT = defer(FIRST, COOLDOWN, timedelta(seconds=30))
SKIPPED = replace(
    FIRST,
    consecutive_revalidation_deferrals=5,
    updated_at=EARLY,
    deferral_until=EARLY + timedelta(hours=1),
    next_attempt_at=EARLY + timedelta(hours=1),
)


@pytest.mark.parametrize(
    "invalid",
    [
        SKIPPED,
        replace(NEXT, updated_at=EARLY),
        replace(
            NEXT,
            deferral_until=COOLDOWN + timedelta(minutes=1),
            next_attempt_at=COOLDOWN + timedelta(minutes=1),
        ),
        replace(NEXT, updated_at=EARLY).terminate(
            terminated_at=EARLY, reason_code="expired"
        ),
        SKIPPED.terminate(terminated_at=COOLDOWN, reason_code="exhausted"),
        replace(SKIPPED, updated_at=COOLDOWN),
        replace(SKIPPED, updated_at=COOLDOWN + timedelta(minutes=42)),
    ],
)
def test_deferrals_respect_committed_cooldown(invalid: Job) -> None:
    async def check() -> None:
        store = Store()
        await seed(store, FIRST)
        with pytest.raises(ports.ConcurrentNotificationUpdateError):
            async with store.session() as uow:
                await uow.jobs.get_by_id(ID)
                await uow.jobs.add(COLLISION)
                await uow.jobs.save(invalid)
                await uow.commit()
        assert store.by_job_id == {ID: FIRST}
        assert store.by_source_event_id == {INTENT.source_event_id: FIRST}
        assert not store.attempt_ids

    asyncio.run(check())


async def persist(store: SessionFactory, job: Job) -> None:
    async with store.session() as uow:
        assert await uow.jobs.get_by_id(ID) is not None
        await uow.jobs.save(job)
        await uow.commit()


@pytest.mark.parametrize(("delay", "minutes"), [(30, 122), (3600, 180)])
def test_deferral_after_broker_ack(delay: int, minutes: int) -> None:
    async def check() -> None:
        store = Store()
        await seed(store, FIRST)
        ack = await service(store).record_broker_acknowledgement(
            ID, acknowledged_at=EARLY
        )
        assert ack == replace(
            FIRST, updated_at=EARLY, broker_delivery_acknowledged_at=EARLY
        )
        second = defer(ack, COOLDOWN, timedelta(seconds=delay))
        await persist(store, second)
        assert store.by_job_id[ID] is second
        assert second.consecutive_revalidation_deferrals == 2
        assert (
            second.next_attempt_at
            == second.deferral_until
            == NOW + timedelta(minutes=minutes)
        )

    asyncio.run(check())


def test_unknown_retry_acknowledgement_survives_reload_and_redelivery() -> None:
    async def check() -> None:
        store = Store()
        await seed(store, UNKNOWN)
        scheduled = UNKNOWN.schedule_retry(next_attempt_at=DUE, recorded_at=LATER)
        await persist(store, scheduled)
        authorization = decisions.dispatch(scheduled, DUE)
        assert isinstance(authorization, decisions.DispatchAuthorization)
        retry = scheduled.start_retry_attempt(
            NEW_ATT, destination_id=DEST, started_at=DUE, authorization=authorization
        )
        await persist(store, retry)
        message = v.TelegramMessageId(99)
        at = DUE + timedelta(seconds=1)
        acknowledged = retry.record_telegram_acknowledgement(
            NEW_ATT, telegram_message_id=message, acknowledged_at=at
        )
        await persist(store, acknowledged)
        async with store.session() as fresh:
            loaded = await fresh.jobs.get_by_id(ID)
        duplicate = await service(store, OTHER).accept_intent(INTENT)
        assert duplicate.created is False
        assert duplicate.job == loaded == acknowledged
        assert loaded.job_id == ID
        assert loaded.status is v.DeliveryOutcome.ACKNOWLEDGED
        assert tuple(a.attempt_id for a in loaded.attempts) == (ATT, NEW_ATT)
        assert loaded.has_ambiguous_attempt is True
        assert loaded.is_definite_failure is False
        evidence = loaded.acceptance_evidence
        assert evidence is not None and evidence.attempt_id == NEW_ATT
        assert evidence.telegram_message_id == message
        assert evidence.acknowledged_at == at
        assert evidence.read_state_known is False

    asyncio.run(check())


def test_unscheduled_retry_preserves_minimum_before_deferral() -> None:
    async def check() -> None:
        store = Store()
        await seed(store, FAILED)
        delayed = defer(SCHEDULED, DUE + timedelta(minutes=1), timedelta(minutes=3))
        with pytest.raises(ports.ConcurrentNotificationUpdateError):
            await persist(store, replace(delayed, updated_at=LATER))
        assert store.by_job_id[ID] is FAILED
        await persist(store, delayed)
        assert store.by_job_id[ID] is delayed

    asyncio.run(check())


def test_late_broker_ack_advances_earliest_deferral_progression() -> None:
    async def check() -> None:
        store = Store()
        await seed(store, FIRST)
        late_ack_at = COOLDOWN + timedelta(minutes=30)
        acked = await service(store).record_broker_acknowledgement(
            ID, acknowledged_at=late_ack_at
        )
        assert acked.updated_at == late_ack_at
        premature_second = replace(
            NEXT,
            broker_delivery_acknowledged_at=late_ack_at,
            updated_at=late_ack_at,
        )
        exhausting_five = replace(
            FIRST,
            broker_delivery_acknowledged_at=late_ack_at,
            updated_at=late_ack_at,
            consecutive_revalidation_deferrals=5,
            deferral_until=late_ack_at + timedelta(hours=1),
            next_attempt_at=late_ack_at + timedelta(hours=1),
        )
        for invalid in (premature_second, exhausting_five):
            with pytest.raises(ports.ConcurrentNotificationUpdateError):
                await persist(store, invalid)
            assert store.by_job_id[ID] == acked
        valid_second = defer(acked, late_ack_at, timedelta(seconds=30))
        assert valid_second.deferral_until == late_ack_at + timedelta(minutes=2)
        await persist(store, valid_second)
        assert store.by_job_id[ID] is valid_second
        delayed_third = defer(
            valid_second,
            late_ack_at + timedelta(minutes=15),
            timedelta(minutes=20),
        )
        await persist(store, delayed_third)
        assert store.by_job_id[ID] is delayed_third

    asyncio.run(check())


def test_multi_step_in_progress_completion_schedule_and_deferral_commits() -> None:
    async def check() -> None:
        store = Store()
        await seed(store, ACTIVE)
        async with store.session() as uow:
            loaded = await uow.jobs.get_by_id(ID)
            assert loaded == ACTIVE
            failed = loaded.record_recoverable_failure(
                ATT, failed_at=LATER, error_code="CONNECT"
            )
            await uow.jobs.save(failed)
            scheduled = failed.schedule_retry(next_attempt_at=DUE, recorded_at=LATER)
            await uow.jobs.save(scheduled)
            deferred = defer(scheduled, DUE, timedelta(seconds=30))
            await uow.jobs.save(deferred)
            await uow.commit()
        assert store.by_job_id[ID] == deferred
        assert store.by_source_event_id[INTENT.source_event_id] == deferred
        assert ATT in store.attempt_ids

    asyncio.run(check())


def test_multi_step_in_progress_rejects_premature_deferral_and_stale_commit() -> None:
    async def check() -> None:
        store = Store()
        await seed(store, ACTIVE)
        failed = ACTIVE.record_recoverable_failure(
            ATT,
            failed_at=LATER,
            error_code="TELEGRAM_RATE_LIMITED",
            retry_after=timedelta(minutes=10),
        )
        rl_due = LATER + timedelta(minutes=10)
        rl_scheduled = failed.schedule_retry(next_attempt_at=rl_due, recorded_at=LATER)
        valid_deferred = defer(rl_scheduled, rl_due, timedelta(seconds=30))
        premature = replace(
            valid_deferred,
            updated_at=LATER + timedelta(seconds=30),
        )
        with pytest.raises(ports.ConcurrentNotificationUpdateError):
            await persist(store, premature)
        assert store.by_job_id[ID] is ACTIVE

        default_hook = store.before_commit

        async def race_other_commit() -> None:
            store.before_commit = default_hook
            competing = ACTIVE.record_recoverable_failure(
                ATT, failed_at=LATER, error_code="CONNECT"
            )
            await persist(store, competing)

        store.before_commit = race_other_commit
        with pytest.raises(ports.ConcurrentNotificationUpdateError):
            async with store.session() as uow:
                loaded = await uow.jobs.get_by_id(ID)
                assert loaded == ACTIVE
                await uow.jobs.save(failed)
                await uow.jobs.save(rl_scheduled)
                await uow.jobs.save(valid_deferred)
                await uow.commit()
        assert store.by_job_id[ID].attempts[-1].outcome_code == "CONNECT"
        assert store.by_job_id[ID].consecutive_revalidation_deferrals == 0

        # Also verify direct single-save progression from IN_PROGRESS -> deferred
        fresh_store = Store()
        await seed(fresh_store, ACTIVE)
        await persist(fresh_store, valid_deferred)
        assert fresh_store.by_job_id[ID] is valid_deferred

    asyncio.run(check())
