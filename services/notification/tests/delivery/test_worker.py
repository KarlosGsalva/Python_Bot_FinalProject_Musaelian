"""Behavioral tests for the Notification delivery worker use case."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from runpy import run_path
from typing import Any, Protocol
from uuid import UUID

import pytest

from notification.delivery.application import ports
from notification.delivery.application import worker as worker_mod
from notification.delivery.application import worker_outcomes as wo
from notification.delivery.application import worker_ports as wp
from notification.delivery.domain import decisions
from notification.delivery.domain import values as v
from notification.delivery.domain.classification import (
    Failure,
)
from notification.delivery.domain.classification import (
    RevalidationFailure as R,
)
from notification.delivery.domain.classification import (
    TelegramFailure as T,
)
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job

Store = run_path(str(Path(__file__).with_name("in_memory.py")))["Store"]
fakes_ns = run_path(str(Path(__file__).with_name("fakes.py")))
FakeRevalidator = fakes_ns["FakeRevalidator"]
FakeTelegramTransport = fakes_ns["FakeTelegramTransport"]

NOW = datetime(2026, 12, 20, tzinfo=UTC)
LATER = NOW + timedelta(seconds=5)
END = NOW + timedelta(days=1)
JOB_ID = v.NotificationJobId(UUID(int=10))
EVENT_ID = v.SourceEventId(UUID(int=11))
RECIPIENT_ID = v.RecipientUserId(UUID(int=12))
TARGET_ID = v.TargetEntityId(UUID(int=13))
ATT_1 = v.DeliveryAttemptId(UUID(int=14))
ATT_2 = v.DeliveryAttemptId(UUID(int=15))
ATT_3 = v.DeliveryAttemptId(UUID(int=16))
DEST_1 = v.TelegramDestinationId(777001)
DEST_2 = v.TelegramDestinationId(777002)
MSG_1 = v.TelegramMessageId(9001)
MSG_2 = v.TelegramMessageId(9002)
APPROVED = v.NotificationCategory.LISTING_MODERATION_APPROVED
REJECTED = v.NotificationCategory.LISTING_MODERATION_REJECTED


def immediate(value: object) -> Callable[[object], Awaitable[object]]:
    async def _respond(_req: object) -> object:
        return value

    return _respond


def sequence(values: list[object]) -> Callable[[object], Awaitable[object]]:
    it = iter(values)

    async def _respond(_req: object) -> object:
        return next(it)

    return _respond


def make_intent(
    category: v.NotificationCategory = APPROVED,
) -> v.LogicalNotificationIntent:
    return v.LogicalNotificationIntent(
        EVENT_ID,
        category.value,
        category,
        RECIPIENT_ID,
        TARGET_ID,
        1,
        NOW,
        correlation_id="corr-1",
    )


def make_job(category: v.NotificationCategory = APPROVED) -> Job:
    return Job(JOB_ID, make_intent(category), NOW)


def make_reval_request(
    intent: v.LogicalNotificationIntent,
) -> wp.RevalidationRequest:
    return wp.RevalidationRequest(
        source_event_id=intent.source_event_id,
        category=intent.category,
        recipient_user_id=intent.recipient_user_id,
        target_entity_id=intent.target_entity_id,
        content_version=intent.content_version,
        correlation_id=intent.correlation_id,
    )


def make_approved(
    intent: v.LogicalNotificationIntent,
    *,
    destination_id: v.TelegramDestinationId = DEST_1,
    is_public_eligible: bool = True,
) -> wp.RevalidationApproved:
    if intent.category is APPROVED:
        ctx = wp.ModerationContext(
            category=intent.category,
            listing_title="Quiet mountain cabin",
            is_public_eligible=is_public_eligible,
        )
    else:
        ctx = wp.ModerationContext(
            category=intent.category,
            listing_title="Quiet mountain cabin",
            rejection_reason_code="MISSING_PHOTOS",
            rejection_reason_text="Please attach clearer exterior photos.",
        )
    return wp.RevalidationApproved(
        source_event_id=intent.source_event_id,
        recipient_user_id=intent.recipient_user_id,
        target_entity_id=intent.target_entity_id,
        content_version=intent.content_version,
        destination_id=destination_id,
        context=ctx,
    )


def test_revalidation_and_transport_port_validation_and_privacy() -> None:
    approved_intent = make_intent(APPROVED)
    rejected_intent = make_intent(REJECTED)
    reval_app = make_reval_request(approved_intent)
    reval_rej = make_reval_request(rejected_intent)
    assert reval_app.correlation_id == "corr-1"
    assert (
        wp.RevalidationRequest(
            EVENT_ID, APPROVED, RECIPIENT_ID, TARGET_ID, 1, None
        ).correlation_id
        is None
    )
    with pytest.raises(v.NotificationValidationError):
        replace(reval_app, correlation_id="bad correlation!")
    with pytest.raises(v.NotificationValidationError):
        replace(reval_app, content_version=0)

    ok_app = make_approved(approved_intent, is_public_eligible=False)
    ok_rej = make_approved(rejected_intent)
    assert ok_app.matches_request(reval_app)
    assert not ok_app.matches_request(reval_rej)
    for secret in ("777001", "Quiet mountain cabin", "clearer exterior photos"):
        assert secret not in repr(ok_app)
        assert secret not in repr(ok_rej)

    bad_approved_cases: list[dict[str, Any]] = [
        dict(listing_title="   "),
        dict(is_public_eligible=1),
        dict(rejection_reason_code="BAD"),
        dict(rejection_reason_text="secret text"),
    ]
    for bad_approved in bad_approved_cases:
        with pytest.raises(v.NotificationValidationError) as caught:
            replace(ok_app.context, **bad_approved)
        assert "secret" not in str(caught.value)

    bad_rejected_cases: list[dict[str, Any]] = [
        dict(is_public_eligible=False),
        dict(rejection_reason_code="bad code"),
        dict(rejection_reason_text="  "),
    ]
    for bad_rejected in bad_rejected_cases:
        with pytest.raises(v.NotificationValidationError):
            replace(ok_rej.context, **bad_rejected)

    assert wp.RevalidationDenied("LISTING_DELETED").reason_code == "LISTING_DELETED"
    with pytest.raises(v.NotificationValidationError):
        wp.RevalidationDenied("bad code")
    assert (
        wp.RevalidationUnavailable(R.TIMEOUT.classify()).failure.code
        == "REVALIDATION_TIMEOUT"
    )
    with pytest.raises(v.NotificationValidationError):
        wp.RevalidationUnavailable(T.RATE_LIMITED.classify())

    send_req = wp.TelegramSendRequest(
        JOB_ID,
        ATT_1,
        1,
        DEST_1,
        REJECTED,
        TARGET_ID,
        1,
        "corr-1",
        ok_rej.context,
    )
    assert send_req.correlation_id == "corr-1"
    assert not hasattr(send_req, "intent")
    assert not hasattr(send_req, "attempt")
    for secret in ("777001", "Quiet mountain cabin", "clearer exterior photos"):
        assert secret not in repr(send_req)
    with pytest.raises(v.NotificationValidationError):
        replace(send_req, category=APPROVED)
    with pytest.raises(v.NotificationValidationError):
        replace(send_req, attempt_number=0)
    with pytest.raises(v.NotificationValidationError):
        replace(send_req, correlation_id="bad id!")

    # from_intent and from_active_job type and IN_PROGRESS status guards
    bad_intent: Any = "not-an-intent"
    with pytest.raises(v.NotificationValidationError):
        wp.RevalidationRequest.from_intent(bad_intent)
    pending_job = make_job(REJECTED)
    active_job = pending_job.start_attempt(
        ATT_1, destination_id=DEST_1, started_at=LATER
    )
    assert (
        wp.TelegramSendRequest.from_active_job(active_job, ok_rej.context) == send_req
    )
    inactive_jobs: list[Any] = [
        "not-a-job",
        pending_job,
        active_job.record_telegram_acknowledgement(
            ATT_1, telegram_message_id=MSG_1, acknowledged_at=LATER
        ),
        pending_job.suppress(suppressed_at=LATER, reason_code="STALE"),
        active_job.record_recoverable_failure(
            ATT_1, failed_at=LATER, error_code="TELEGRAM_CONNECT_BEFORE_SEND"
        ),
        active_job.record_unknown_outcome(
            ATT_1, recorded_at=LATER, reason_code="TELEGRAM_TIMEOUT_AFTER_SEND"
        ),
        active_job.record_terminal_failure(
            ATT_1, failed_at=LATER, error_code="TELEGRAM_BOT_BLOCKED"
        ),
    ]
    for inactive in inactive_jobs:
        with pytest.raises(v.NotificationValidationError):
            wp.TelegramSendRequest.from_active_job(inactive, ok_rej.context)

    zero = timezone(timedelta(0), "zero")
    accepted = wp.TelegramSendAccepted(MSG_1, LATER.astimezone(zero))
    assert accepted.acknowledged_at == LATER and accepted.acknowledged_at.tzinfo is UTC
    assert (
        wp.TelegramSendFailed(T.BOT_BLOCKED.classify()).failure.code
        == "TELEGRAM_BOT_BLOCKED"
    )
    with pytest.raises(v.NotificationValidationError):
        wp.TelegramSendFailed(R.TIMEOUT.classify())


def test_process_delivery_result_invariants() -> None:
    job = make_job()
    active = job.start_attempt(ATT_1, destination_id=DEST_1, started_at=LATER)
    ack = active.record_telegram_acknowledgement(
        ATT_1, telegram_message_id=MSG_1, acknowledged_at=LATER
    )
    perm_failed = active.record_terminal_failure(
        ATT_1, failed_at=LATER, error_code="TELEGRAM_BOT_BLOCKED"
    )
    rec = active.record_recoverable_failure(
        ATT_1, failed_at=LATER, error_code="TELEGRAM_CONNECT_BEFORE_SEND"
    )
    due = LATER + timedelta(seconds=30)
    rec_sched = rec.schedule_retry(next_attempt_at=due, recorded_at=LATER)
    auth_rec = active.record_recoverable_failure(
        ATT_1, failed_at=LATER, error_code="TELEGRAM_BOT_AUTH_FAILED"
    )
    auth_sched = auth_rec.schedule_retry(next_attempt_at=due, recorded_at=LATER)
    auth_expired = auth_rec.terminate(terminated_at=END, reason_code="DELIVERY_EXPIRED")
    auth_defer_expired = auth_rec.terminate(
        terminated_at=END - timedelta(seconds=15), reason_code="DELIVERY_EXPIRED"
    )
    auth_reval_exhausted = auth_rec.terminate(
        terminated_at=due, reason_code="REVALIDATION_UNAVAILABLE_EXHAUSTED"
    )
    unk = active.record_unknown_outcome(
        ATT_1, recorded_at=LATER, reason_code="TELEGRAM_TIMEOUT_AFTER_SEND"
    )
    unk_sched = unk.schedule_retry(next_attempt_at=due, recorded_at=LATER)
    expired = job.terminate(terminated_at=END, reason_code="DELIVERY_EXPIRED")
    reval_fail = R.TIMEOUT.classify()
    reval_dec = decisions.evaluate_revalidation(job, LATER, reval_fail)
    assert reval_dec.next_attempt_at is not None
    deferred = job.record_revalidation_deferral(
        next_attempt_at=reval_dec.next_attempt_at,
        recorded_at=LATER,
        deferral_count=1,
        failure=reval_fail,
        decision=reval_dec,
    )

    # Valid job-level terminal & escalation-consistent outcomes
    assert (
        wo.ProcessDeliveryResult(wo.WorkerOutcomeKind.TERMINAL_FAILURE, expired).attempt
        is None
    )
    assert (
        wo.ProcessDeliveryResult(
            wo.WorkerOutcomeKind.TERMINAL_FAILURE,
            expired,
            revalidation_failure_code="REVALIDATION_TIMEOUT",
        ).revalidation_failure_code
        == "REVALIDATION_TIMEOUT"
    )
    assert (
        wo.ProcessDeliveryResult(
            wo.WorkerOutcomeKind.TERMINAL_FAILURE,
            expired,
            revalidation_failure_code="REVALIDATION_SERVICE_AUTH_FAILED",
            requires_operational_escalation=True,
        ).requires_operational_escalation
        is True
    )
    assert (
        wo.ProcessDeliveryResult(
            wo.WorkerOutcomeKind.TERMINAL_FAILURE,
            auth_expired,
            revalidation_failure_code="REVALIDATION_TIMEOUT",
            requires_operational_escalation=True,
        ).requires_operational_escalation
        is True
    )
    assert (
        wo.ProcessDeliveryResult(
            wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED,
            auth_sched,
            attempt=auth_sched.attempts[-1],
            next_attempt_at=due,
            requires_operational_escalation=True,
        ).requires_operational_escalation
        is True
    )
    assert (
        wo.ProcessDeliveryResult(
            wo.WorkerOutcomeKind.DEFERRED,
            deferred,
            next_attempt_at=deferred.next_attempt_at,
            revalidation_failure_code="REVALIDATION_SERVICE_AUTH_FAILED",
            requires_operational_escalation=True,
        ).requires_operational_escalation
        is True
    )
    assert (
        wo.ProcessDeliveryResult(
            wo.WorkerOutcomeKind.ACKNOWLEDGED, ack, attempt=ack.attempts[-1]
        ).revalidation_failure_code
        is None
    )
    assert (
        wo.ProcessDeliveryResult(
            wo.WorkerOutcomeKind.DEFERRED,
            deferred,
            next_attempt_at=deferred.next_attempt_at,
            revalidation_failure_code="REVALIDATION_TIMEOUT",
        ).next_attempt_at
        == deferred.next_attempt_at
    )

    invalid_results: list[dict[str, Any]] = [
        # Reproduced Finding 3 cases
        dict(
            kind=wo.WorkerOutcomeKind.ACKNOWLEDGED,
            job=active,
            attempt=active.attempts[-1],
        ),
        dict(
            kind=wo.WorkerOutcomeKind.TERMINAL_FAILURE,
            job=perm_failed,
            attempt=None,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED,
            job=perm_failed,
            attempt=perm_failed.attempts[-1],
            next_attempt_at=None,
            is_ambiguous_retry=True,
            duplicate_risk_accepted=True,
        ),
        # Additional strict status/schedule/flag consistency cases
        dict(kind=wo.WorkerOutcomeKind.ACKNOWLEDGED, job=ack, attempt=None),
        dict(
            kind=wo.WorkerOutcomeKind.ALREADY_TERMINAL,
            job=ack,
            attempt=ack.attempts[-1],
        ),
        dict(kind=wo.WorkerOutcomeKind.ALREADY_TERMINAL, job=job),
        dict(kind=wo.WorkerOutcomeKind.ALREADY_IN_PROGRESS, job=job),
        dict(kind=wo.WorkerOutcomeKind.SUPPRESSED, job=job),
        dict(kind=wo.WorkerOutcomeKind.NOT_DUE_YET, job=job, next_attempt_at=due),
        dict(
            kind=wo.WorkerOutcomeKind.NOT_DUE_YET,
            job=rec_sched,
            next_attempt_at=due + timedelta(seconds=1),
        ),
        dict(
            kind=wo.WorkerOutcomeKind.DEFERRED,
            job=job,
            next_attempt_at=LATER,
            revalidation_failure_code="REVALIDATION_TIMEOUT",
        ),
        dict(
            kind=wo.WorkerOutcomeKind.DEFERRED,
            job=deferred,
            next_attempt_at=deferred.next_attempt_at,
            revalidation_failure_code=None,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.DEFERRED,
            job=deferred,
            next_attempt_at=None,
            revalidation_failure_code="REVALIDATION_TIMEOUT",
        ),
        dict(
            kind=wo.WorkerOutcomeKind.DEFERRED,
            job=deferred,
            next_attempt_at=deferred.next_attempt_at,
            revalidation_failure_code="TELEGRAM_BOT_BLOCKED",
        ),
        dict(
            kind=wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED,
            job=rec_sched,
            attempt=rec_sched.attempts[-1],
            next_attempt_at=due,
            is_ambiguous_retry=True,
            duplicate_risk_accepted=True,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED,
            job=unk_sched,
            attempt=unk_sched.attempts[-1],
            next_attempt_at=due,
            is_ambiguous_retry=False,
            duplicate_risk_accepted=False,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED,
            job=unk_sched,
            attempt=unk_sched.attempts[-1],
            next_attempt_at=due,
            is_ambiguous_retry=True,
            duplicate_risk_accepted=False,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.TERMINAL_FAILURE,
            job=perm_failed,
            attempt=perm_failed.attempts[-1],
            revalidation_failure_code="REVALIDATION_TIMEOUT",
        ),
        dict(
            kind=wo.WorkerOutcomeKind.ACKNOWLEDGED,
            job=ack,
            attempt=ack.attempts[-1],
            revalidation_failure_code="REVALIDATION_TIMEOUT",
        ),
        # Contradictory operational escalation combinations
        dict(
            kind=wo.WorkerOutcomeKind.DEFERRED,
            job=deferred,
            next_attempt_at=deferred.next_attempt_at,
            revalidation_failure_code="REVALIDATION_SERVICE_AUTH_FAILED",
            requires_operational_escalation=False,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.DEFERRED,
            job=deferred,
            next_attempt_at=deferred.next_attempt_at,
            revalidation_failure_code="REVALIDATION_TIMEOUT",
            requires_operational_escalation=True,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED,
            job=auth_sched,
            attempt=auth_sched.attempts[-1],
            next_attempt_at=due,
            requires_operational_escalation=False,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED,
            job=rec_sched,
            attempt=rec_sched.attempts[-1],
            next_attempt_at=due,
            requires_operational_escalation=True,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.TERMINAL_FAILURE,
            job=expired,
            revalidation_failure_code="REVALIDATION_SERVICE_AUTH_FAILED",
            requires_operational_escalation=False,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.TERMINAL_FAILURE,
            job=expired,
            revalidation_failure_code="REVALIDATION_TIMEOUT",
            requires_operational_escalation=True,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.TERMINAL_FAILURE,
            job=auth_expired,
            requires_operational_escalation=False,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.TERMINAL_FAILURE,
            job=auth_expired,
            revalidation_failure_code="REVALIDATION_TIMEOUT",
            requires_operational_escalation=False,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.TERMINAL_FAILURE,
            job=auth_defer_expired,
            revalidation_failure_code="REVALIDATION_TIMEOUT",
            requires_operational_escalation=True,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.TERMINAL_FAILURE,
            job=auth_reval_exhausted,
            revalidation_failure_code="REVALIDATION_TIMEOUT",
            requires_operational_escalation=True,
        ),
        dict(
            kind=wo.WorkerOutcomeKind.TERMINAL_FAILURE,
            job=perm_failed,
            attempt=perm_failed.attempts[-1],
            requires_operational_escalation=True,
        ),
    ]
    for invalid in invalid_results:
        with pytest.raises(v.NotificationValidationError):
            wo.ProcessDeliveryResult(**invalid)


class MemoryStore(Protocol):
    by_job_id: dict[v.NotificationJobId, Job]
    before_save: Callable[[], Awaitable[None]]
    before_commit: Callable[[], Awaitable[None]]

    def session(self) -> ports.NotificationDeliveryUnitOfWork: ...


async def seed(store: MemoryStore, job: Job) -> None:
    async with store.session() as uow:
        await uow.jobs.add(job)
        await uow.commit()


def make_worker(
    store: MemoryStore,
    revalidator: wp.DeliveryRevalidator,
    transport: wp.TelegramDeliveryTransport,
    *,
    clock: Callable[[], datetime],
    attempt_ids: list[v.DeliveryAttemptId] | None = None,
) -> worker_mod.NotificationDeliveryWorkerService:
    ids = iter(attempt_ids or [ATT_1, ATT_2, ATT_3])
    return worker_mod.NotificationDeliveryWorkerService(
        store.session,
        revalidator,
        transport,
        clock=clock,
        attempt_id_factory=lambda: next(ids),
    )


def test_worker_constructor_and_job_id_validation() -> None:
    store = Store()
    reval = FakeRevalidator(immediate(wp.RevalidationDenied("STOP")))
    trans = FakeTelegramTransport(immediate(wp.TelegramSendAccepted(MSG_1, LATER)))
    bad_args: list[tuple[Any, Any, Any, Any, Any]] = [
        ("bad", reval, trans, lambda: NOW, lambda: ATT_1),
        (store.session, object(), trans, lambda: NOW, lambda: ATT_1),
        (store.session, reval, object(), lambda: NOW, lambda: ATT_1),
        (store.session, reval, trans, "bad", lambda: ATT_1),
        (store.session, reval, trans, lambda: NOW, "bad"),
    ]
    for args in bad_args:
        with pytest.raises(v.NotificationValidationError):
            worker_mod.NotificationDeliveryWorkerService(
                args[0],
                args[1],
                args[2],
                clock=args[3],
                attempt_id_factory=args[4],
            )
    svc = make_worker(store, reval, trans, clock=lambda: NOW)
    bad_job_id: Any = "not-a-job-id"
    with pytest.raises(v.NotificationValidationError):
        asyncio.run(svc.process_job(bad_job_id))
    with pytest.raises(ports.NotificationJobNotFoundError):
        asyncio.run(svc.process_job(JOB_ID))


def test_preflight_guards_and_unscheduled_retry_recovery() -> None:
    async def never_reval(_req: wp.RevalidationRequest) -> wp.RevalidationResult:
        raise AssertionError("Revalidator must not be called")

    async def never_send(_req: wp.TelegramSendRequest) -> wp.TelegramSendResult:
        raise AssertionError("Transport must not be called")

    async def check() -> None:
        reval = FakeRevalidator(never_reval)
        trans = FakeTelegramTransport(never_send)

        base = make_job()
        active = base.start_attempt(ATT_1, destination_id=DEST_1, started_at=LATER)
        acked = active.record_telegram_acknowledgement(
            ATT_1, telegram_message_id=MSG_1, acknowledged_at=LATER
        )
        for terminal in (
            acked,
            base.suppress(suppressed_at=LATER, reason_code="STALE"),
            base.terminate(terminated_at=LATER, reason_code="DELIVERY_EXPIRED"),
        ):
            store = Store()
            await seed(store, terminal)
            res = await make_worker(
                store, reval, trans, clock=lambda: LATER
            ).process_job(JOB_ID)
            assert res.kind is wo.WorkerOutcomeKind.ALREADY_TERMINAL
            assert res.job == terminal and res.attempt is None

        store_active = Store()
        await seed(store_active, active)
        res_act = await make_worker(
            store_active, reval, trans, clock=lambda: LATER
        ).process_job(JOB_ID)
        assert res_act.kind is wo.WorkerOutcomeKind.ALREADY_IN_PROGRESS
        assert res_act.job == active

        failed = active.record_recoverable_failure(
            ATT_1, failed_at=LATER, error_code="TELEGRAM_CONNECT_BEFORE_SEND"
        )
        due = LATER + timedelta(seconds=30)
        scheduled = failed.schedule_retry(next_attempt_at=due, recorded_at=LATER)
        store_due = Store()
        await seed(store_due, scheduled)
        res_nd = await make_worker(
            store_due, reval, trans, clock=lambda: LATER + timedelta(seconds=10)
        ).process_job(JOB_ID)
        assert res_nd.kind is wo.WorkerOutcomeKind.NOT_DUE_YET
        assert res_nd.next_attempt_at == due

        store_exp = Store()
        await seed(store_exp, base)
        res_exp = await make_worker(
            store_exp, reval, trans, clock=lambda: END
        ).process_job(JOB_ID)
        assert res_exp.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
        assert res_exp.job.terminal_reason_code == "DELIVERY_EXPIRED"

        store_unsched = Store()
        auth_failed = active.record_recoverable_failure(
            ATT_1, failed_at=LATER, error_code="TELEGRAM_BOT_AUTH_FAILED"
        )
        await seed(store_unsched, auth_failed)
        res_sched = await make_worker(
            store_unsched, reval, trans, clock=lambda: LATER
        ).process_job(JOB_ID)
        assert res_sched.kind is wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED
        assert res_sched.next_attempt_at == due
        assert res_sched.requires_operational_escalation is True
        assert res_sched.attempt == auth_failed.attempts[-1]

        unknown = active.record_unknown_outcome(
            ATT_1, recorded_at=LATER, reason_code="TELEGRAM_TIMEOUT_AFTER_SEND"
        )
        store_unk = Store()
        await seed(store_unk, unknown)
        res_unk = await make_worker(
            store_unk, reval, trans, clock=lambda: LATER
        ).process_job(JOB_ID)
        assert res_unk.kind is wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED
        assert (
            res_unk.is_ambiguous_retry is True
            and res_unk.duplicate_risk_accepted is True
        )
        assert res_unk.next_attempt_at == due

        store_unk_exp = Store()
        await seed(store_unk_exp, unknown)
        res_unk_exp = await make_worker(
            store_unk_exp, reval, trans, clock=lambda: END
        ).process_job(JOB_ID)
        assert res_unk_exp.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
        assert res_unk_exp.job.terminal_reason_code == "DELIVERY_EXPIRED"
        assert res_unk_exp.job.has_ambiguous_attempt is True
        assert res_unk_exp.job.is_definite_failure is False
        assert not reval.requests and not trans.requests

    asyncio.run(check())


def test_revalidation_denied_unavailable_mismatched_clock_regression_and_expiry() -> (
    None
):
    async def never_send(_req: wp.TelegramSendRequest) -> wp.TelegramSendResult:
        raise AssertionError("Transport must not be called")

    async def check() -> None:
        trans = FakeTelegramTransport(never_send)

        # Denied -> SUPPRESSED preserving prior attempt history
        base = make_job()
        active = base.start_attempt(ATT_1, destination_id=DEST_1, started_at=LATER)
        unknown = active.record_unknown_outcome(
            ATT_1, recorded_at=LATER, reason_code="TELEGRAM_TIMEOUT_AFTER_SEND"
        )
        due = LATER + timedelta(seconds=30)
        scheduled = unknown.schedule_retry(next_attempt_at=due, recorded_at=LATER)
        store_den = Store()
        await seed(store_den, scheduled)
        reval_den = FakeRevalidator(immediate(wp.RevalidationDenied("LISTING_DELETED")))
        res_den = await make_worker(
            store_den, reval_den, trans, clock=lambda: due
        ).process_job(JOB_ID)
        assert res_den.kind is wo.WorkerOutcomeKind.SUPPRESSED
        assert res_den.job.terminal_reason_code == "LISTING_DELETED"
        assert res_den.job.suppressed_at == due
        assert res_den.job.has_ambiguous_attempt is True
        assert res_den.revalidation_failure_code is None
        assert reval_den.requests == [make_reval_request(base.intent)]

        # Clock regression after revalidation (due at +30s, clock returns +29s)
        for reval_reply in (
            make_approved(base.intent),
            wp.RevalidationUnavailable(R.TIMEOUT.classify()),
        ):
            store_reg = Store()
            await seed(store_reg, scheduled)
            writes = 0

            async def count_write() -> None:
                nonlocal writes
                writes += 1

            store_reg.before_save = count_write
            store_reg.before_commit = count_write
            reg_times = iter([due, due - timedelta(seconds=1)])
            res_reg = await make_worker(
                store_reg,
                FakeRevalidator(immediate(reval_reply)),
                trans,
                clock=lambda times=reg_times: next(times),
            ).process_job(JOB_ID)
            assert res_reg.kind is wo.WorkerOutcomeKind.NOT_DUE_YET
            assert res_reg.next_attempt_at == due
            assert res_reg.job == scheduled
            assert store_reg.by_job_id[JOB_ID] == scheduled
            assert writes == 0

        # Unavailable 401/403 (5 deferrals + 6th exhaustion) preserves diagnostics & escalation
        store_unavail = Store()
        await seed(store_unavail, base)
        now = NOW
        reval_auth = FakeRevalidator(
            immediate(wp.RevalidationUnavailable(R.SERVICE_AUTH_FAILED.classify()))
        )
        svc_unavail = make_worker(store_unavail, reval_auth, trans, clock=lambda: now)
        for expected_count, delay_s in enumerate((30, 120, 600, 1800, 3600), 1):
            res = await svc_unavail.process_job(JOB_ID)
            assert res.kind is wo.WorkerOutcomeKind.DEFERRED
            assert res.revalidation_failure_code == "REVALIDATION_SERVICE_AUTH_FAILED"
            assert res.requires_operational_escalation is True
            assert res.job.consecutive_revalidation_deferrals == expected_count
            assert res.next_attempt_at == now + timedelta(seconds=delay_s)
            assert res.next_attempt_at is not None
            now = res.next_attempt_at
        res_ex = await svc_unavail.process_job(JOB_ID)
        assert res_ex.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
        assert res_ex.job.terminal_reason_code == "REVALIDATION_UNAVAILABLE_EXHAUSTED"
        assert res_ex.revalidation_failure_code == "REVALIDATION_SERVICE_AUTH_FAILED"
        assert res_ex.requires_operational_escalation is True
        assert res_ex.job.attempts == ()

        # Mixed-failure: Telegram 401 -> 6 revalidation timeouts terminates cleanly
        store_mix_ex = Store()
        await seed(store_mix_ex, base)
        now_mix = LATER
        reval_mix_ex = FakeRevalidator(
            sequence(
                [
                    make_approved(base.intent),
                    *(
                        wp.RevalidationUnavailable(R.TIMEOUT.classify())
                        for _ in range(6)
                    ),
                ]
            )
        )
        trans_401_once = FakeTelegramTransport(
            immediate(wp.TelegramSendFailed(T.BOT_AUTH_FAILED.classify()))
        )
        svc_mix_ex = make_worker(
            store_mix_ex, reval_mix_ex, trans_401_once, clock=lambda: now_mix
        )
        first_401 = await svc_mix_ex.process_job(JOB_ID)
        assert first_401.kind is wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED
        assert first_401.requires_operational_escalation is True
        assert first_401.next_attempt_at is not None
        now_mix = first_401.next_attempt_at
        for _ in range(5):
            step = await svc_mix_ex.process_job(JOB_ID)
            assert step.kind is wo.WorkerOutcomeKind.DEFERRED
            assert step.requires_operational_escalation is False
            assert step.next_attempt_at is not None
            now_mix = step.next_attempt_at
        res_mix_ex = await svc_mix_ex.process_job(JOB_ID)
        assert res_mix_ex.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
        assert (
            res_mix_ex.job.terminal_reason_code == "REVALIDATION_UNAVAILABLE_EXHAUSTED"
        )
        assert res_mix_ex.revalidation_failure_code == "REVALIDATION_TIMEOUT"
        assert res_mix_ex.requires_operational_escalation is False
        assert len(res_mix_ex.job.attempts) == 1
        assert res_mix_ex.job.attempts[0].outcome_code == "TELEGRAM_BOT_AUTH_FAILED"
        assert store_mix_ex.by_job_id[JOB_ID] == res_mix_ex.job
        again_ex = await svc_mix_ex.process_job(JOB_ID)
        assert again_ex.kind is wo.WorkerOutcomeKind.ALREADY_TERMINAL

        # Mixed-failure: Telegram 401 -> revalidation timeout with 15s remaining expires cleanly
        store_mix_exp = Store()
        await seed(store_mix_exp, base)
        now_exp = LATER
        reval_mix_exp = FakeRevalidator(
            sequence(
                [
                    make_approved(base.intent),
                    wp.RevalidationUnavailable(R.TIMEOUT.classify()),
                ]
            )
        )
        trans_401_exp = FakeTelegramTransport(
            immediate(wp.TelegramSendFailed(T.BOT_AUTH_FAILED.classify()))
        )
        svc_mix_exp = make_worker(
            store_mix_exp, reval_mix_exp, trans_401_exp, clock=lambda: now_exp
        )
        first_exp = await svc_mix_exp.process_job(JOB_ID)
        assert first_exp.kind is wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED
        now_exp = END - timedelta(seconds=15)
        res_mix_exp = await svc_mix_exp.process_job(JOB_ID)
        assert res_mix_exp.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
        assert res_mix_exp.job.terminal_reason_code == "DELIVERY_EXPIRED"
        assert res_mix_exp.revalidation_failure_code == "REVALIDATION_TIMEOUT"
        assert res_mix_exp.requires_operational_escalation is False
        assert len(res_mix_exp.job.attempts) == 1
        assert res_mix_exp.job.attempts[0].outcome_code == "TELEGRAM_BOT_AUTH_FAILED"
        assert store_mix_exp.by_job_id[JOB_ID] == res_mix_exp.job
        again_exp = await svc_mix_exp.process_job(JOB_ID)
        assert again_exp.kind is wo.WorkerOutcomeKind.ALREADY_TERMINAL

        # Revalidation 429 Retry-After respected + distinct code
        store_429 = Store()
        await seed(store_429, base)
        reval_429 = FakeRevalidator(
            immediate(
                wp.RevalidationUnavailable(
                    R.RATE_LIMITED.classify(timedelta(seconds=90))
                )
            )
        )
        res_429 = await make_worker(
            store_429, reval_429, trans, clock=lambda: NOW
        ).process_job(JOB_ID)
        assert res_429.kind is wo.WorkerOutcomeKind.DEFERRED
        assert res_429.revalidation_failure_code == "REVALIDATION_RATE_LIMITED"
        assert res_429.next_attempt_at == NOW + timedelta(seconds=90)

        # Exception, malformed return, and EVERY individual field mismatch -> REVALIDATION_INVALID_RESPONSE
        async def boom(_r: wp.RevalidationRequest) -> object:
            raise RuntimeError("raw secret payload")

        approved = make_approved(make_intent(APPROVED))
        mismatched_replies: list[object] = [
            "bad-object",
            replace(approved, source_event_id=v.SourceEventId(UUID(int=991))),
            make_approved(make_intent(REJECTED)),
            replace(approved, recipient_user_id=v.RecipientUserId(UUID(int=992))),
            replace(approved, target_entity_id=v.TargetEntityId(UUID(int=993))),
            replace(approved, content_version=2),
        ]
        for handler in (boom, *(immediate(reply) for reply in mismatched_replies)):
            store_bad = Store()
            await seed(store_bad, base)
            res_bad = await make_worker(
                store_bad, FakeRevalidator(handler), trans, clock=lambda: NOW
            ).process_job(JOB_ID)
            assert res_bad.kind is wo.WorkerOutcomeKind.DEFERRED
            assert res_bad.revalidation_failure_code == "REVALIDATION_INVALID_RESPONSE"
            assert res_bad.job.attempts == ()

        # asyncio.CancelledError propagates cleanly from revalidator with zero writes
        async def cancelled(_r: wp.RevalidationRequest) -> object:
            raise asyncio.CancelledError

        store_cancel = Store()
        await seed(store_cancel, base)
        with pytest.raises(asyncio.CancelledError):
            await make_worker(
                store_cancel, FakeRevalidator(cancelled), trans, clock=lambda: NOW
            ).process_job(JOB_ID)
        assert store_cancel.by_job_id[JOB_ID] == base

        # Expiry crossing while revalidation is in flight -> DELIVERY_EXPIRED with zero send
        store_fly = Store()
        await seed(store_fly, base)
        times = iter([END - timedelta(seconds=1), END])
        res_fly = await make_worker(
            store_fly,
            FakeRevalidator(immediate(make_approved(make_intent()))),
            trans,
            clock=lambda: next(times),
        ).process_job(JOB_ID)
        assert res_fly.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
        assert res_fly.job.terminal_reason_code == "DELIVERY_EXPIRED"
        assert res_fly.job.attempts == ()
        assert not trans.requests

    asyncio.run(check())


def test_happy_path_updated_destination_and_post_expiry_ack() -> None:
    async def check() -> None:
        for category in (APPROVED, REJECTED):
            store = Store()
            job = make_job(category)
            await seed(store, job)
            saw_in_progress = False

            async def send_and_verify(
                req: wp.TelegramSendRequest,
                current_store: MemoryStore = store,
                expected_cat: v.NotificationCategory = category,
            ) -> wp.TelegramSendResult:
                nonlocal saw_in_progress
                committed = current_store.by_job_id[JOB_ID]
                assert committed.status is v.DeliveryOutcome.IN_PROGRESS
                assert committed.attempts[-1].attempt_id == req.attempt_id
                assert req.attempt_number == 1
                assert req.destination_id == DEST_1
                assert req.category is expected_cat
                assert req.correlation_id == "corr-1"
                saw_in_progress = True
                return wp.TelegramSendAccepted(MSG_1, END + timedelta(seconds=5))

            reval = FakeRevalidator(immediate(make_approved(job.intent)))
            trans = FakeTelegramTransport(send_and_verify)
            svc = make_worker(store, reval, trans, clock=lambda: LATER)
            res = await svc.process_job(JOB_ID)
            assert saw_in_progress
            assert res.kind is wo.WorkerOutcomeKind.ACKNOWLEDGED
            assert res.job.is_telegram_acknowledged is True
            assert res.job.acceptance_evidence is not None
            assert res.job.acceptance_evidence.acknowledged_at == END + timedelta(
                seconds=5
            )
            assert res.job.acceptance_evidence.read_state_known is False
            assert res.attempt == res.job.attempts[-1]

            before_reval = len(reval.requests)
            before_send = len(trans.requests)
            again = await svc.process_job(JOB_ID)
            assert again.kind is wo.WorkerOutcomeKind.ALREADY_TERMINAL
            assert len(reval.requests) == before_reval
            assert len(trans.requests) == before_send

        # Retry uses updated authoritative destination D2 while preserving D1 on attempt 1
        store2 = Store()
        job2 = make_job(APPROVED)
        await seed(store2, job2)
        now = LATER
        reval2 = FakeRevalidator(
            sequence(
                [
                    make_approved(job2.intent, destination_id=DEST_1),
                    make_approved(job2.intent, destination_id=DEST_2),
                ]
            )
        )
        trans2 = FakeTelegramTransport(
            sequence(
                [
                    wp.TelegramSendFailed(T.CONNECT_BEFORE_SEND.classify()),
                    wp.TelegramSendAccepted(MSG_2, LATER + timedelta(seconds=31)),
                ]
            )
        )
        svc2 = make_worker(
            store2, reval2, trans2, clock=lambda: now, attempt_ids=[ATT_1, ATT_2]
        )
        r1 = await svc2.process_job(JOB_ID)
        assert r1.kind is wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED
        assert r1.next_attempt_at == LATER + timedelta(seconds=30)
        assert r1.next_attempt_at is not None
        now = r1.next_attempt_at
        r2 = await svc2.process_job(JOB_ID)
        assert r2.kind is wo.WorkerOutcomeKind.ACKNOWLEDGED
        assert r2.job.attempts[0].destination_id == DEST_1
        assert r2.job.attempts[1].destination_id == DEST_2
        assert r2.job.acceptance_evidence is not None
        assert r2.job.acceptance_evidence.destination_id == DEST_2

    asyncio.run(check())


def test_failures_ambiguity_invalid_ack_q1_p3_and_cancellation() -> None:
    async def check() -> None:
        job = make_job()
        reval = FakeRevalidator(immediate(make_approved(job.intent)))

        # Permanent rejection -> TERMINAL_FAILURE immediately
        store_perm = Store()
        await seed(store_perm, job)
        r_perm = await make_worker(
            store_perm,
            reval,
            FakeTelegramTransport(
                immediate(wp.TelegramSendFailed(T.BOT_BLOCKED.classify()))
            ),
            clock=lambda: LATER,
        ).process_job(JOB_ID)
        assert r_perm.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
        assert r_perm.job.terminal_reason_code == "TELEGRAM_BOT_BLOCKED"
        assert r_perm.attempt == r_perm.job.attempts[-1]

        # Telegram 401 escalation through retry-budget exhaustion
        store_401 = Store()
        await seed(store_401, job)
        now = LATER
        ids = [v.DeliveryAttemptId(UUID(int=200 + i)) for i in range(5)]
        svc_401 = make_worker(
            store_401,
            reval,
            FakeTelegramTransport(
                immediate(wp.TelegramSendFailed(T.BOT_AUTH_FAILED.classify()))
            ),
            clock=lambda: now,
            attempt_ids=ids,
        )
        for _ in range(4):
            res = await svc_401.process_job(JOB_ID)
            assert res.kind is wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED
            assert res.requires_operational_escalation is True
            assert res.next_attempt_at is not None
            now = res.next_attempt_at
        res_5 = await svc_401.process_job(JOB_ID)
        assert res_5.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
        assert res_5.job.terminal_reason_code == "RETRY_BUDGET_EXHAUSTED"
        assert res_5.requires_operational_escalation is True

        # Telegram 401 reaching expiry preserves mandatory escalation
        store_401_exp = Store()
        await seed(store_401_exp, job)
        near_end = END - timedelta(seconds=10)
        res_401_exp = await make_worker(
            store_401_exp,
            reval,
            FakeTelegramTransport(
                immediate(wp.TelegramSendFailed(T.BOT_AUTH_FAILED.classify()))
            ),
            clock=lambda: near_end,
        ).process_job(JOB_ID)
        assert res_401_exp.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
        assert res_401_exp.job.terminal_reason_code == "DELIVERY_EXPIRED"
        assert res_401_exp.requires_operational_escalation is True

        # Pre-start acknowledged_at, transport exception, malformed result -> UNKNOWN
        async def boom(_r: wp.TelegramSendRequest) -> object:
            raise RuntimeError("secret network error")

        for handler in (
            immediate(wp.TelegramSendAccepted(MSG_1, NOW)),
            boom,
            immediate("malformed"),
        ):
            store_unk = Store()
            await seed(store_unk, job)
            res_u = await make_worker(
                store_unk, reval, FakeTelegramTransport(handler), clock=lambda: LATER
            ).process_job(JOB_ID)
            assert res_u.kind is wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED
            assert res_u.job.status is v.DeliveryOutcome.UNKNOWN
            assert res_u.attempt is not None
            assert res_u.attempt.outcome_code == "TELEGRAM_UNREADABLE_RESPONSE"
            assert (
                res_u.is_ambiguous_retry is True
                and res_u.duplicate_risk_accepted is True
            )

        # UNKNOWN -> ACKNOWLEDGED succeeds while preserving historical ambiguity
        store_ua = Store()
        await seed(store_ua, job)
        now = LATER
        svc_ua = make_worker(
            store_ua,
            reval,
            FakeTelegramTransport(
                sequence(
                    [
                        wp.TelegramSendFailed(T.UNCERTAIN_5XX.classify()),
                        wp.TelegramSendAccepted(MSG_2, LATER + timedelta(seconds=31)),
                    ]
                )
            ),
            clock=lambda: now,
            attempt_ids=[ATT_1, ATT_2],
        )
        ua1 = await svc_ua.process_job(JOB_ID)
        assert ua1.kind is wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED
        assert ua1.next_attempt_at is not None
        now = ua1.next_attempt_at
        ua2 = await svc_ua.process_job(JOB_ID)
        assert ua2.kind is wo.WorkerOutcomeKind.ACKNOWLEDGED
        assert ua2.job.has_ambiguous_attempt is True
        assert ua2.job.acceptance_evidence is not None
        assert ua2.job.acceptance_evidence.attempt_id == ATT_2

        # UNKNOWN -> UNKNOWN exhausts ambiguity budget immediately
        store_uu = Store()
        await seed(store_uu, job)
        now = LATER
        svc_uu = make_worker(
            store_uu,
            reval,
            FakeTelegramTransport(
                immediate(wp.TelegramSendFailed(T.TIMEOUT_AFTER_SEND.classify()))
            ),
            clock=lambda: now,
            attempt_ids=[ATT_1, ATT_2],
        )
        uu1 = await svc_uu.process_job(JOB_ID)
        assert uu1.kind is wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED
        assert uu1.next_attempt_at is not None
        now = uu1.next_attempt_at
        uu2 = await svc_uu.process_job(JOB_ID)
        assert uu2.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
        assert uu2.job.terminal_reason_code == "UNKNOWN_OUTCOME_BUDGET_EXHAUSTED"
        assert uu2.job.has_ambiguous_attempt is True
        assert uu2.job.is_definite_failure is False

        # Q1 mixed recovery: UNCERTAIN_5XX -> RATE_LIMITED(600s) -> UNCERTAIN_5XX
        store_q1 = Store()
        await seed(store_q1, job)
        now = LATER
        svc_q1 = make_worker(
            store_q1,
            reval,
            FakeTelegramTransport(
                sequence(
                    [
                        wp.TelegramSendFailed(T.UNCERTAIN_5XX.classify()),
                        wp.TelegramSendFailed(
                            T.RATE_LIMITED.classify(timedelta(seconds=600))
                        ),
                        wp.TelegramSendFailed(T.UNCERTAIN_5XX.classify()),
                    ]
                )
            ),
            clock=lambda: now,
            attempt_ids=[ATT_1, ATT_2, ATT_3],
        )
        q1 = await svc_q1.process_job(JOB_ID)
        assert q1.kind is wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED
        assert q1.next_attempt_at is not None
        now = q1.next_attempt_at
        q2 = await svc_q1.process_job(JOB_ID)
        assert q2.kind is wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED
        assert q2.next_attempt_at == now + timedelta(seconds=600)
        assert q2.job.ambiguous_retries_used == 1
        assert q2.next_attempt_at is not None
        now = q2.next_attempt_at
        q3 = await svc_q1.process_job(JOB_ID)
        assert q3.kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE
        assert q3.job.terminal_reason_code == "UNKNOWN_OUTCOME_BUDGET_EXHAUSTED"
        assert q3.job.has_ambiguous_attempt is True
        assert q3.job.is_definite_failure is False

        # asyncio.CancelledError in transport propagates cleanly leaving committed IN_PROGRESS
        async def cancelled_send(_r: wp.TelegramSendRequest) -> object:
            raise asyncio.CancelledError

        store_c = Store()
        await seed(store_c, job)
        with pytest.raises(asyncio.CancelledError):
            await make_worker(
                store_c,
                reval,
                FakeTelegramTransport(cancelled_send),
                clock=lambda: LATER,
            ).process_job(JOB_ID)
        assert store_c.by_job_id[JOB_ID].status is v.DeliveryOutcome.IN_PROGRESS

    asyncio.run(check())


def test_stale_claim_protection_concurrent_races_and_late_broker_ack() -> None:
    async def check() -> None:
        job = make_job()

        # 1. Deterministic pre-send race with asyncio.Event: exactly one worker claims and sends once
        store = Store()
        await seed(store, job)
        entered = 0
        both_revalidated = asyncio.Event()

        async def synced_reval(_r: wp.RevalidationRequest) -> wp.RevalidationResult:
            nonlocal entered
            entered += 1
            if entered == 2:
                both_revalidated.set()
            await both_revalidated.wait()
            return make_approved(job.intent)

        reval = FakeRevalidator(synced_reval)
        trans = FakeTelegramTransport(immediate(wp.TelegramSendAccepted(MSG_1, LATER)))
        w1 = make_worker(store, reval, trans, clock=lambda: LATER, attempt_ids=[ATT_1])
        w2 = make_worker(store, reval, trans, clock=lambda: LATER, attempt_ids=[ATT_2])
        results = await asyncio.gather(
            w1.process_job(JOB_ID), w2.process_job(JOB_ID), return_exceptions=True
        )
        ok_results = [r for r in results if isinstance(r, wo.ProcessDeliveryResult)]
        conflicts = [
            r for r in results if isinstance(r, ports.ConcurrentNotificationUpdateError)
        ]
        assert len(ok_results) == 1 and len(conflicts) == 1
        assert len(trans.requests) == 1
        assert ok_results[0].kind is wo.WorkerOutcomeKind.ACKNOWLEDGED

        # 2. Pre-send drift, claim-save conflict, and claim-commit conflict -> zero sends
        for hook_name in ("reval", "before_save", "before_commit"):
            store_c = Store()
            await seed(store_c, job)
            trans_zero = FakeTelegramTransport(
                immediate(wp.TelegramSendAccepted(MSG_1, LATER))
            )
            mutated = False

            async def suppress_external(
                target_store: MemoryStore = store_c,
            ) -> None:
                nonlocal mutated
                if mutated:
                    return
                mutated = True
                async with target_store.session() as uow:
                    loaded = await uow.jobs.get_by_id(JOB_ID)
                    assert loaded is not None
                    await uow.jobs.save(
                        loaded.suppress(suppressed_at=LATER, reason_code="STALE")
                    )
                    await uow.commit()

            if hook_name == "reval":

                async def drift_reval(
                    _r: wp.RevalidationRequest,
                    mutate: Callable[[], Awaitable[None]] = suppress_external,
                ) -> wp.RevalidationResult:
                    await mutate()
                    return make_approved(job.intent)

                reval_c = FakeRevalidator(drift_reval)
            else:
                setattr(store_c, hook_name, suppress_external)
                reval_c = FakeRevalidator(immediate(make_approved(job.intent)))

            with pytest.raises(ports.ConcurrentNotificationUpdateError):
                await make_worker(
                    store_c, reval_c, trans_zero, clock=lambda: LATER
                ).process_job(JOB_ID)
            assert trans_zero.requests == []
            assert store_c.by_job_id[JOB_ID].status is v.DeliveryOutcome.SUPPRESSED

        # 3. Post-send stale claim cannot overwrite committed evidence
        store_post = Store()
        await seed(store_post, job)

        async def supersede_mid_send(
            _r: wp.TelegramSendRequest,
        ) -> wp.TelegramSendResult:
            async with store_post.session() as uow:
                loaded = await uow.jobs.get_by_id(JOB_ID)
                assert loaded is not None
                finished = loaded.record_telegram_acknowledgement(
                    ATT_1, telegram_message_id=MSG_2, acknowledged_at=LATER
                )
                await uow.jobs.save(finished)
                await uow.commit()
            return wp.TelegramSendFailed(T.BOT_BLOCKED.classify())

        with pytest.raises(ports.ConcurrentNotificationUpdateError):
            await make_worker(
                store_post,
                FakeRevalidator(immediate(make_approved(job.intent))),
                FakeTelegramTransport(supersede_mid_send),
                clock=lambda: LATER,
            ).process_job(JOB_ID)
        committed = store_post.by_job_id[JOB_ID]
        assert committed.status is v.DeliveryOutcome.ACKNOWLEDGED
        assert committed.acceptance_evidence is not None
        assert committed.acceptance_evidence.telegram_message_id == MSG_2

        # 4. Concurrent late broker ack during revalidation is preserved
        store_ack = Store()
        await seed(store_ack, job)
        ack_time = LATER + timedelta(seconds=10)

        async def ack_during_reval(_r: wp.RevalidationRequest) -> wp.RevalidationResult:
            async with store_ack.session() as uow:
                loaded = await uow.jobs.get_by_id(JOB_ID)
                assert loaded is not None
                await uow.jobs.save(
                    loaded.record_broker_delivery_acknowledgement(
                        acknowledged_at=ack_time
                    )
                )
                await uow.commit()
            return make_approved(job.intent)

        res_ack = await make_worker(
            store_ack,
            FakeRevalidator(ack_during_reval),
            FakeTelegramTransport(immediate(wp.TelegramSendAccepted(MSG_1, ack_time))),
            clock=lambda: LATER,
        ).process_job(JOB_ID)
        assert res_ack.kind is wo.WorkerOutcomeKind.ACKNOWLEDGED
        assert res_ack.job.broker_delivery_acknowledged_at == ack_time

        # 5. Late broker ack (+60s) during _send preserves observed failure timing (+10s)
        #    for recoverable, unknown, and permanent Telegram failures
        observed_at = NOW + timedelta(seconds=10)
        broker_at = NOW + timedelta(seconds=60)
        failure_cases = (
            (
                T.CONNECT_BEFORE_SEND.classify(),
                wo.WorkerOutcomeKind.RECOVERABLE_FAILURE_SCHEDULED,
                broker_at + timedelta(seconds=30),
            ),
            (
                T.UNCERTAIN_5XX.classify(),
                wo.WorkerOutcomeKind.UNKNOWN_SCHEDULED,
                broker_at + timedelta(seconds=30),
            ),
            (
                T.BOT_BLOCKED.classify(),
                wo.WorkerOutcomeKind.TERMINAL_FAILURE,
                None,
            ),
        )
        for failure, expected_kind, expected_next in failure_cases:
            store_late = Store()
            await seed(store_late, job)

            async def send_with_late_broker_ack(
                _r: wp.TelegramSendRequest,
                target_store: MemoryStore = store_late,
                reply_failure: Failure = failure,
            ) -> wp.TelegramSendResult:
                async with target_store.session() as uow:
                    loaded = await uow.jobs.get_by_id(JOB_ID)
                    assert loaded is not None
                    await uow.jobs.save(
                        loaded.record_broker_delivery_acknowledgement(
                            acknowledged_at=broker_at
                        )
                    )
                    await uow.commit()
                return wp.TelegramSendFailed(reply_failure)

            send_times = iter([LATER, LATER, observed_at])
            res_late = await make_worker(
                store_late,
                FakeRevalidator(immediate(make_approved(job.intent))),
                FakeTelegramTransport(send_with_late_broker_ack),
                clock=lambda times=send_times: next(times),
            ).process_job(JOB_ID)
            assert res_late.kind is expected_kind
            assert res_late.attempt is not None
            assert res_late.attempt.completed_at == observed_at
            assert res_late.job.broker_delivery_acknowledged_at == broker_at
            assert res_late.job.updated_at == broker_at
            assert res_late.next_attempt_at == expected_next
            if expected_kind is wo.WorkerOutcomeKind.TERMINAL_FAILURE:
                assert res_late.job.terminated_at == observed_at

    asyncio.run(check())
