from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import pytest

from notification.delivery.domain import values as v
from notification.delivery.domain.classification import RevalidationFailure as R
from notification.delivery.domain.classification import TelegramFailure as T
from notification.delivery.domain.decisions import (
    Decision,
    DispatchAuthorization,
    dispatch,
    evaluate_retry,
    evaluate_revalidation,
)
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.domain.policy import policy_for
from notification.delivery.domain.values import DeliveryOutcome as O
from notification.delivery.domain.values import NotificationCategory as Category


def seconds(n: int) -> timedelta:
    return timedelta(seconds=n)


@pytest.mark.parametrize("category", list(Category))
def test_bounds(category: Category) -> None:
    p = policy_for(category)
    assert (
        p.max_total_attempts,
        p.max_ambiguous_retries,
        p.max_revalidation_deferrals,
    ) == (5, 1, 5)
    assert p.retry_delays == tuple(map(seconds, (30, 120, 600, 1800)))
    assert p.revalidation_deferral_delays == (*p.retry_delays, seconds(3600))
    assert p.expiry_window == timedelta(days=1)
    assert not p.allows_retry_after_acknowledgement
    assert not p.allows_alternative_contact_fallback
    with pytest.raises(v.NotificationValidationError):
        policy_for(category.value)  # ty: ignore[invalid-argument-type]
    bad: list[dict[str, Any]] = [{"max_total_attempts": x} for x in (False, 0, 4, 5.0)]
    bad.extend({"max_ambiguous_retries": x} for x in (True, -1, 5))
    bad.extend({"max_revalidation_deferrals": x} for x in (True, -1, 6))
    bad.extend(
        [
            {"expiry_window": seconds(0)},
            {"retry_delays": list(p.retry_delays)},
            {"retry_delays": (seconds(-1),) * 4},
            {"allows_retry_after_acknowledgement": 1},
            {"allows_alternative_contact_fallback": None},
        ]
    )
    for changes in bad:
        with pytest.raises(v.NotificationValidationError):
            replace(p, **changes)


def test_classification() -> None:
    for evidence in T:
        result = evidence.classify()
        assert result.requires_operational_escalation == (evidence is T.BOT_AUTH_FAILED)
        assert result.code == "TELEGRAM_" + evidence.name
        if evidence in (T.BOT_BLOCKED, T.CHAT_UNAVAILABLE, T.BAD_REQUEST):
            assert result.outcome is O.TERMINAL_FAILURE
        elif evidence in (
            T.CONNECT_BEFORE_SEND,
            T.RATE_LIMITED,
            T.REJECTED_5XX,
            T.BOT_AUTH_FAILED,
        ):
            assert result.outcome is O.RECOVERABLE_FAILURE
        else:
            assert result.outcome is O.UNKNOWN
    assert T.UNCERTAIN_5XX.classify().outcome is O.UNKNOWN
    for failure in R:
        result = failure.classify()
        assert result.outcome is None
        assert result.code == "REVALIDATION_" + failure.name
        assert result.requires_operational_escalation == (
            failure is R.SERVICE_AUTH_FAILED
        )
    for limited in (T.RATE_LIMITED, R.RATE_LIMITED):
        assert limited.classify(seconds(0)).retry_after == seconds(0)
        for invalid in (seconds(-1), "raw secret"):
            with pytest.raises(v.NotificationValidationError) as error:
                limited.classify(invalid)  # ty: ignore[invalid-argument-type]
            assert "secret" not in str(error.value)
    with pytest.raises(v.NotificationValidationError):
        T.BAD_REQUEST.classify(seconds(10))


NOW = datetime(2026, 12, 20, tzinfo=UTC)
END = NOW + timedelta(days=1)
DEST = v.TelegramDestinationId(1)
ID = v.DeliveryAttemptId(UUID(int=5))
CAT = Category.LISTING_MODERATION_APPROVED
JOB = Job(
    v.NotificationJobId(UUID(int=1)),
    v.LogicalNotificationIntent(
        v.SourceEventId(UUID(int=2)),
        CAT.value,
        CAT,
        v.RecipientUserId(UUID(int=3)),
        v.TargetEntityId(UUID(int=4)),
        1,
        NOW,
    ),
    NOW,
)
ACTIVE = JOB.start_attempt(ID, destination_id=DEST, started_at=NOW)
UNKNOWN = ACTIVE.record_unknown_outcome(ID, recorded_at=NOW, reason_code="TIMEOUT")
FAILED = ACTIVE.record_recoverable_failure(ID, failed_at=NOW, error_code="CONNECT")
INVALID = v.NotificationValidationError
STATE = v.NotificationStateError


def failed(kind: T, delay: timedelta | None = None) -> Job:
    return ACTIVE.record_recoverable_failure(
        ID, failed_at=NOW, error_code=kind.classify().code, retry_after=delay
    )


def schedule(job: Job, now: datetime = NOW) -> Job:
    due = evaluate_retry(job, now).next_attempt_at
    assert due
    return job.schedule_retry(next_attempt_at=due, recorded_at=now)


@pytest.mark.parametrize("job", [JOB, UNKNOWN, FAILED])
def test_terminal_history(job: Job) -> None:
    scheduled = replace(job, next_attempt_at=NOW + seconds(30))
    late = scheduled.record_broker_delivery_acknowledgement(acknowledged_at=END)
    assert late.next_attempt_at == scheduled.next_attempt_at
    stopped = scheduled.terminate(terminated_at=NOW, reason_code="STOP")
    assert stopped.attempts == job.attempts and stopped.next_attempt_at is None
    assert stopped.is_definite_failure == (job is not UNKNOWN)
    assert (
        stopped.record_broker_delivery_acknowledgement(
            acknowledged_at=END
        ).terminated_at
        == NOW
    )
    for changes in (
        dict(terminated_at=None),
        dict(terminated_at=END),
        dict(next_attempt_at=END),
        dict(terminal_reason_code="bad code"),
    ):
        with pytest.raises(INVALID):
            replace(stopped, **changes)
    with pytest.raises(INVALID):
        replace(job, terminated_at=NOW)
    with pytest.raises(INVALID):
        replace(job, next_attempt_at=NOW - seconds(1))


def test_invalid_history() -> None:
    permanent = ACTIVE.record_terminal_failure(ID, failed_at=NOW, error_code="STOP")
    with pytest.raises(INVALID):
        replace(permanent, terminated_at=END, updated_at=END)
    for count in (True, -1, 1):
        with pytest.raises(INVALID):
            replace(ACTIVE, consecutive_revalidation_deferrals=count)
    with pytest.raises(STATE):
        ACTIVE.terminate(terminated_at=NOW, reason_code="STOP")


def retry(job: Job, at: datetime) -> Job:

    auth = dispatch(job, at)
    assert isinstance(auth, DispatchAuthorization)
    return job.start_retry_attempt(
        v.DeliveryAttemptId(UUID(int=10 + job.attempt_count)),
        destination_id=DEST,
        started_at=at,
        authorization=auth,
    )


def test_budget() -> None:
    job = FAILED
    now = NOW
    for n in (30, 120, 600, 1800):
        due = now + seconds(n)
        decision = evaluate_retry(job, now)
        assert decision.next_attempt_at == due and not decision.is_ambiguous_retry
        job = job.schedule_retry(next_attempt_at=due, recorded_at=now)
        assert dispatch(job, now) == Decision(not_due_yet=True)
        started = retry(job, due)
        assert started.next_attempt_at is None
        now = due
        job = started.record_recoverable_failure(
            started.attempts[-1].attempt_id, failed_at=now, error_code="CONNECT"
        )
    check_exhaustion(job, now)
    assert job.attempt_count == 5
    assert (
        evaluate_retry(job, now)
        == dispatch(job, now)
        == Decision(reason_code="RETRY_BUDGET_EXHAUSTED")
    )


def test_rate_and_expiry() -> None:
    for delay in (1, 60):
        failure = T.RATE_LIMITED.classify(seconds(delay))
        assert evaluate_retry(
            failed(T.RATE_LIMITED, seconds(delay)), NOW, failure
        ).next_attempt_at == NOW + seconds(max(30, delay))
    expired = Decision(reason_code="DELIVERY_EXPIRED")
    assert (
        evaluate_retry(FAILED, END)
        == evaluate_retry(FAILED, END - seconds(30))
        == dispatch(JOB, END)
        == expired
    )
    assert (
        evaluate_retry(
            failed(T.RATE_LIMITED, timedelta.max),
            NOW,
            T.RATE_LIMITED.classify(timedelta.max),
        )
        == expired
    )
    assert evaluate_retry(
        failed(T.BOT_AUTH_FAILED), NOW, T.BOT_AUTH_FAILED.classify()
    ).requires_operational_escalation
    with pytest.raises(STATE):
        evaluate_retry(JOB, NOW)
    with pytest.raises(INVALID):
        FAILED.schedule_retry(next_attempt_at=NOW, recorded_at=NOW)


def test_ambiguity() -> None:
    decision = evaluate_retry(UNKNOWN, NOW)
    assert decision.is_ambiguous_retry and decision.duplicate_risk_accepted
    assert UNKNOWN.ambiguous_retries_used == 0
    due = NOW + seconds(30)
    scheduled = schedule(UNKNOWN)
    auth = dispatch(scheduled, due)
    assert isinstance(auth, DispatchAuthorization)
    assert auth.is_ambiguous_retry and auth.duplicate_risk_accepted
    started = retry(scheduled, due)
    assert started.ambiguous_retries_used == 1
    attempt = started.attempts[-1].attempt_id
    uncertain = started.record_unknown_outcome(
        attempt, recorded_at=due, reason_code="TIMEOUT"
    )
    check_exhaustion(uncertain, due)
    assert uncertain.attempts[0] == UNKNOWN.attempts[0]
    assert (
        evaluate_retry(uncertain, due)
        == dispatch(uncertain, due)
        == Decision("UNKNOWN_OUTCOME_BUDGET_EXHAUSTED")
    )
    known = started.record_recoverable_failure(
        attempt, failed_at=due, error_code="CONNECT"
    )
    assert evaluate_retry(known, due) == Decision(next_attempt_at=due + seconds(120))


def test_last_unknown() -> None:
    job = FAILED
    now = NOW
    for i in range(2, 6):
        job = schedule(job, now)
        assert job.next_attempt_at
        now = job.next_attempt_at
        started = retry(job, now)
        attempt = started.attempts[-1].attempt_id
        if i == 5:
            job = started.record_unknown_outcome(
                attempt, recorded_at=now, reason_code="TIMEOUT"
            )
        else:
            job = started.record_recoverable_failure(
                attempt, failed_at=now, error_code="CONNECT"
            )
    assert evaluate_retry(job, now) == Decision("RETRY_BUDGET_EXHAUSTED")


@pytest.mark.parametrize("initial", [JOB, FAILED, UNKNOWN])
def test_deferrals(initial: Job) -> None:
    initial = schedule(initial) if initial.attempts else initial
    job = initial
    start = now = initial.next_attempt_at or NOW
    failure = R.SERVICE_AUTH_FAILED.classify()
    for count, n in enumerate((30, 120, 600, 1800, 3600), 1):
        decision = evaluate_revalidation(job, now, failure)
        due = now + seconds(n)
        assert decision == Decision(
            next_attempt_at=due,
            deferral_count=count,
            requires_operational_escalation=True,
        )
        job = job.record_revalidation_deferral(
            next_attempt_at=due,
            recorded_at=now,
            deferral_count=count,
            failure=failure,
            decision=decision,
        )
        assert job.attempts == initial.attempts and job.ambiguous_retries_used == 0
        now = due
    assert evaluate_revalidation(job, now, failure) == Decision(
        "REVALIDATION_UNAVAILABLE_EXHAUSTED", requires_operational_escalation=True
    )
    assert (
        job.terminate(
            terminated_at=now, reason_code="STOP"
        ).consecutive_revalidation_deferrals
        == 5
    )
    with pytest.raises(STATE):
        job.record_revalidation_deferral(
            next_attempt_at=now + seconds(3600),
            recorded_at=now,
            deferral_count=6,
            decision=evaluate_revalidation(job, now, failure),
            failure=failure,
        )
    with pytest.raises(INVALID):
        replace(job, consecutive_revalidation_deferrals=6)
    suppressed = job.suppress(suppressed_at=now, reason_code="STALE")
    started = (
        job.start_attempt(ID, destination_id=DEST, started_at=now)
        if job.status is O.PENDING
        else retry(job, now)
    )
    for result in (suppressed, started):
        assert (
            result.consecutive_revalidation_deferrals == 0
            and result.next_attempt_at is None
        )
    limited = R.RATE_LIMITED.classify(seconds(90))
    assert evaluate_revalidation(
        initial, start, limited
    ).next_attempt_at == start + seconds(90)
    assert evaluate_revalidation(initial, END, limited) == Decision("DELIVERY_EXPIRED")
    for bad in (True, 2):
        with pytest.raises(INVALID):
            initial.record_revalidation_deferral(
                next_attempt_at=END,
                recorded_at=start,
                deferral_count=bad,
                decision=evaluate_revalidation(initial, start, failure),
                failure=failure,
            )


def test_dispatch_guards() -> None:
    scheduled = schedule(UNKNOWN)
    auth = dispatch(scheduled, NOW + seconds(30))
    assert isinstance(auth, DispatchAuthorization)
    for changes in (
        dict(job_id=v.NotificationJobId(UUID(int=20))),
        dict(attempt_number=3),
        dict(attempt_number=2.0),
        dict(expires_at=END + seconds(1)),
        dict(is_ambiguous_retry=False),
        dict(duplicate_risk_accepted=1),
    ):
        with pytest.raises(INVALID):
            forged = replace(auth, **changes)
            scheduled.start_retry_attempt(
                v.DeliveryAttemptId(UUID(int=10)),
                destination_id=DEST,
                started_at=NOW + seconds(30),
                authorization=forged,
            )
    scheduled = UNKNOWN.schedule_retry(
        next_attempt_at=NOW + seconds(30), recorded_at=NOW
    )
    for at in (NOW, END):
        with pytest.raises(STATE):
            scheduled.start_retry_attempt(
                v.DeliveryAttemptId(UUID(int=10)),
                destination_id=DEST,
                started_at=at,
                authorization=auth,
            )
    with pytest.raises(STATE):
        UNKNOWN.start_retry_attempt(
            ID, destination_id=DEST, started_at=NOW, authorization=auth
        )
    with pytest.raises(STATE):
        JOB.start_attempt(ID, destination_id=DEST, started_at=END)
    ack = ACTIVE.record_telegram_acknowledgement(
        ID, telegram_message_id=v.TelegramMessageId(7), acknowledged_at=END + seconds(1)
    )
    evidence = ack.acceptance_evidence
    assert evidence and evidence.destination_id == DEST and evidence.attempt_id == ID
    assert evidence.telegram_message_id.value == 7 and evidence.acknowledged_at > END
    assert not evidence.read_state_known
    for job in (
        ACTIVE,
        ack,
        JOB.suppress(suppressed_at=NOW, reason_code="STOP"),
        JOB.terminate(terminated_at=NOW, reason_code="STOP"),
    ):
        with pytest.raises(STATE):
            dispatch(job, END)
        with pytest.raises(STATE):
            evaluate_retry(job, NOW)
        with pytest.raises(STATE):
            evaluate_revalidation(job, NOW, R.TIMEOUT.classify())
    with pytest.raises(INVALID) as caught:
        JOB.terminate(terminated_at=END, reason_code="secret token")
    assert "secret" not in str(caught.value)


def test_wrong_boundary_and_time_guards() -> None:
    with pytest.raises(INVALID):
        evaluate_retry(FAILED, NOW, R.INVALID_RESPONSE.classify())
    with pytest.raises(INVALID):
        evaluate_revalidation(JOB, NOW, T.RATE_LIMITED.classify())
    with pytest.raises(INVALID):
        dispatch(JOB, NOW.replace(tzinfo=None))
    with pytest.raises(STATE):
        JOB.schedule_retry(next_attempt_at=END, recorded_at=NOW)
    late = FAILED.record_broker_delivery_acknowledgement(
        acknowledged_at=NOW + seconds(1)
    )
    with pytest.raises(INVALID):
        late.schedule_retry(next_attempt_at=END, recorded_at=NOW)
    with pytest.raises(INVALID):
        late.terminate(terminated_at=NOW, reason_code="STOP")
    with pytest.raises(INVALID):
        retry(late, NOW)
    with pytest.raises(STATE):
        # An outstanding initial deferral prevents an early start.
        replace(JOB, next_attempt_at=NOW + seconds(30)).start_attempt(
            ID, destination_id=DEST, started_at=NOW
        )


def test_post_expiry_failures() -> None:
    permanent = ACTIVE.record_terminal_failure(ID, failed_at=END, error_code="STOP")
    assert permanent.terminated_at == permanent.attempts[-1].completed_at == END
    for job in (
        ACTIVE.record_unknown_outcome(ID, recorded_at=END, reason_code="TIMEOUT"),
        ACTIVE.record_recoverable_failure(ID, failed_at=END, error_code="CONNECT"),
    ):
        decision = evaluate_retry(job, END)
        assert decision.reason_code == "DELIVERY_EXPIRED"
        assert job.attempts[-1].completed_at == END


@pytest.mark.parametrize("job", [UNKNOWN, FAILED])
def test_unscheduled(job: Job) -> None:
    with pytest.raises(STATE):
        dispatch(job, NOW)
    with pytest.raises(STATE):
        evaluate_revalidation(job, NOW, R.TIMEOUT.classify())
    assert dispatch(job, END) == Decision("DELIVERY_EXPIRED")


def test_regressed_clocks() -> None:
    completed = ACTIVE.record_recoverable_failure(
        ID, failed_at=NOW + seconds(1), error_code="FAIL"
    )
    scheduled = schedule(FAILED, NOW + seconds(2))
    late = scheduled.record_broker_delivery_acknowledgement(acknowledged_at=END)
    for job, at in [
        (FAILED, NOW - seconds(1)),
        (completed, NOW),
        (scheduled, NOW),
        (late, END - seconds(1)),
    ]:
        with pytest.raises(INVALID):
            dispatch(job, at)
        with pytest.raises(INVALID):
            evaluate_retry(job, at)
        with pytest.raises(INVALID):
            evaluate_revalidation(job, at, R.TIMEOUT.classify())


def test_auth_escalation() -> None:
    job = replace(failed(T.BOT_AUTH_FAILED))
    now = NOW
    for delay in (30, 120, 600, 1800):
        decision = evaluate_retry(job, now)
        assert decision.requires_operational_escalation
        assert decision == evaluate_retry(job, now, T.BOT_AUTH_FAILED.classify())
        assert evaluate_retry(job, END) == Decision(
            "DELIVERY_EXPIRED", requires_operational_escalation=True
        )
        with pytest.raises(INVALID):
            evaluate_retry(job, now, T.CONNECT_BEFORE_SEND.classify())
        started = retry(schedule(job, now), now + seconds(delay))
        now += seconds(delay)
        job = started.record_recoverable_failure(
            started.attempts[-1].attempt_id,
            failed_at=now,
            error_code="TELEGRAM_BOT_AUTH_FAILED",
        )
    assert now == NOW + seconds(2550)
    assert (
        evaluate_retry(job, now)
        == dispatch(job, now)
        == Decision("RETRY_BUDGET_EXHAUSTED", requires_operational_escalation=True)
    )
    with pytest.raises(INVALID):
        evaluate_retry(FAILED, NOW, T.BOT_AUTH_FAILED.classify())


def test_retained_rate_limit() -> None:
    job = failed(T.RATE_LIMITED, seconds(600))
    assert evaluate_retry(job, NOW) == Decision(next_attempt_at=NOW + seconds(600))
    for evidence in (
        T.RATE_LIMITED.classify(),
        T.RATE_LIMITED.classify(seconds(30)),
        T.CONNECT_BEFORE_SEND.classify(),
    ):
        with pytest.raises(INVALID):
            evaluate_retry(job, NOW, evidence)
    for attempt in (UNKNOWN.attempts[0], FAILED.attempts[0]):
        with pytest.raises(INVALID):
            replace(attempt, retry_after=seconds(1))
    for bad in (seconds(-1), "raw secret"):
        with pytest.raises(INVALID) as caught:
            replace(job.attempts[0], retry_after=bad)
        assert "secret" not in str(caught.value)


def check_exhaustion(job: Job, now: datetime) -> None:
    due = now + seconds(3600)
    with pytest.raises(STATE):
        job.schedule_retry(recorded_at=now, next_attempt_at=due)
    with pytest.raises(INVALID):
        replace(job, next_attempt_at=due)
    extra = replace(
        job.attempts[-1],
        attempt_id=v.DeliveryAttemptId(UUID(int=999)),
        attempt_number=job.attempt_count + 1,
        started_at=due,
        completed_at=due,
    )
    with pytest.raises(INVALID):
        replace(job, attempts=(*job.attempts, extra), updated_at=due)


@pytest.mark.parametrize("at,due", [(NOW, END), (END, END + seconds(60))])
def test_expiry_mutations(at: datetime, due: datetime) -> None:
    with pytest.raises(STATE):
        FAILED.schedule_retry(recorded_at=at, next_attempt_at=due)
    with pytest.raises(STATE):
        JOB.record_revalidation_deferral(
            recorded_at=at,
            next_attempt_at=due,
            deferral_count=1,
            failure=R.TIMEOUT.classify(),
            decision=evaluate_revalidation(JOB, at, R.TIMEOUT.classify()),
        )
    with pytest.raises(INVALID):
        replace(FAILED, next_attempt_at=due)
    with pytest.raises(INVALID):
        replace(
            ACTIVE,
            attempts=(replace(ACTIVE.attempts[0], started_at=due),),
            updated_at=due,
        )


@pytest.mark.parametrize("delay", [30, 600])
def test_minimum_retry(delay: int) -> None:
    job = failed(T.RATE_LIMITED, seconds(delay)) if delay > 30 else FAILED
    with pytest.raises(INVALID):
        job.schedule_retry(recorded_at=NOW, next_attempt_at=NOW + seconds(1))
    with pytest.raises(INVALID):
        replace(job, next_attempt_at=NOW + seconds(delay - 1))
    scheduled = schedule(job)
    with pytest.raises(STATE):
        scheduled.schedule_retry(recorded_at=NOW, next_attempt_at=NOW + seconds(30))
    restarted = retry(replace(scheduled), NOW + seconds(700))
    first, second = restarted.attempts
    with pytest.raises(INVALID):
        replace(
            restarted,
            attempts=(first, replace(second, started_at=NOW + seconds(delay - 1))),
        )
    ack = restarted.record_telegram_acknowledgement(
        second.attempt_id,
        telegram_message_id=v.TelegramMessageId(8),
        acknowledged_at=END + seconds(1),
    )
    assert replace(ack).is_telegram_acknowledged


def test_revalidation_cooldowns() -> None:
    limited = R.RATE_LIMITED.classify(seconds(600))
    with pytest.raises(INVALID):
        JOB.record_revalidation_deferral(
            recorded_at=NOW,
            next_attempt_at=NOW + seconds(30),
            deferral_count=1,
            failure=limited,
            decision=evaluate_revalidation(JOB, NOW, limited),
        )
    deferred = JOB.record_revalidation_deferral(
        recorded_at=NOW,
        next_attempt_at=NOW + seconds(600),
        deferral_count=1,
        failure=limited,
        decision=evaluate_revalidation(JOB, NOW, limited),
    )
    for job in (schedule(failed(T.RATE_LIMITED, seconds(600))), deferred):
        for failure in (
            R.TIMEOUT.classify(),
            R.RATE_LIMITED.classify(),
            R.RATE_LIMITED.classify(seconds(1)),
        ):
            assert evaluate_revalidation(job, NOW, failure) == Decision(
                not_due_yet=True
            )
            with pytest.raises(STATE):
                job.record_revalidation_deferral(
                    recorded_at=NOW,
                    next_attempt_at=NOW + seconds(30),
                    deferral_count=job.consecutive_revalidation_deferrals + 1,
                    decision=evaluate_revalidation(job, NOW, failure),
                    failure=failure,
                )
    for due in (None, NOW + seconds(30)):
        with pytest.raises(INVALID):
            replace(deferred, next_attempt_at=due)
    for job in (FAILED, UNKNOWN):
        with pytest.raises(STATE):
            job.record_revalidation_deferral(
                recorded_at=NOW,
                next_attempt_at=NOW + seconds(30),
                deferral_count=1,
                failure=limited,
                decision=evaluate_revalidation(JOB, NOW, limited),
            )
    permanent = ACTIVE.record_terminal_failure(ID, failed_at=NOW, error_code="STOP")
    with pytest.raises(INVALID):
        replace(permanent, consecutive_revalidation_deferrals=1)


def test_mismatched_revalidation_evidence() -> None:
    limited = R.RATE_LIMITED.classify(seconds(600))
    decision = evaluate_revalidation(JOB, NOW, limited)
    for failure in (
        R.RATE_LIMITED.classify(),
        R.RATE_LIMITED.classify(seconds(30)),
        R.CONNECT_FAILED.classify(),
    ):
        with pytest.raises(INVALID):
            JOB.record_revalidation_deferral(
                recorded_at=NOW,
                next_attempt_at=NOW + seconds(30),
                deferral_count=1,
                failure=failure,
                decision=decision,
            )
    with pytest.raises(INVALID):
        JOB.record_revalidation_deferral(
            recorded_at=NOW,
            next_attempt_at=NOW + seconds(30),
            deferral_count=1,
            failure=limited,
            decision=replace(decision, next_attempt_at=NOW + seconds(30)),
        )


def test_due_state_and_evidence_errors() -> None:
    planned = schedule(FAILED)
    with pytest.raises(INVALID):
        evaluate_revalidation(planned, NOW, T.CONNECT_BEFORE_SEND.classify())
    with pytest.raises(STATE) as caught:
        planned.record_revalidation_deferral(
            recorded_at=NOW,
            next_attempt_at=NOW + seconds(30),
            deferral_count=1,
            failure=R.TIMEOUT.classify(),
            decision=evaluate_revalidation(JOB, NOW, R.TIMEOUT.classify()),
        )
    assert type(caught.value) is STATE
    with pytest.raises(STATE):
        JOB.start_retry_attempt(
            ID,
            destination_id=DEST,
            started_at=NOW,
            authorization=DispatchAuthorization(JOB.job_id, 1, END, False, False),
        )
    with pytest.raises(INVALID) as bad:
        ACTIVE.record_recoverable_failure(ID, failed_at=NOW, error_code="secret token")
    assert type(bad.value) is INVALID and "secret" not in str(bad.value)


def test_restored_deferral_minimum() -> None:
    limited = R.RATE_LIMITED.classify(seconds(600))
    job = JOB.record_revalidation_deferral(
        recorded_at=NOW,
        next_attempt_at=NOW + seconds(700),
        deferral_count=1,
        failure=limited,
        decision=evaluate_revalidation(JOB, NOW, limited),
    )
    assert job.deferral_until == NOW + seconds(600)
    with pytest.raises(INVALID):
        replace(job, deferral_until=None)
    with pytest.raises(INVALID):
        replace(job, next_attempt_at=NOW + seconds(599))
    assert (
        job.start_attempt(
            ID, destination_id=DEST, started_at=NOW + seconds(701)
        ).deferral_until
        is None
    )
    assert job.terminate(terminated_at=END, reason_code="STOP").deferral_until is None
    assert job.suppress(suppressed_at=END, reason_code="STOP").deferral_until is None


@pytest.mark.parametrize("kind", [*T, *R])
def test_canonical_attempt_codes(kind: T | R) -> None:
    failure = kind.classify()
    code = failure.code
    for job in (
        FAILED,
        UNKNOWN,
        ACTIVE.record_terminal_failure(ID, failed_at=NOW, error_code="STOP"),
    ):
        if job.status is failure.outcome:
            attempt = replace(job.attempts[0], outcome_code=code)
            reason = code if job.status is O.TERMINAL_FAILURE else None
            assert (
                replace(job, attempts=(attempt,), terminal_reason_code=reason).status
                is job.status
            )
            continue
        with pytest.raises(INVALID):
            replace(job, attempts=(replace(job.attempts[0], outcome_code=code),))
        with pytest.raises(INVALID):
            if job.status is O.RECOVERABLE_FAILURE:
                ACTIVE.record_recoverable_failure(ID, failed_at=NOW, error_code=code)
            elif job.status is O.UNKNOWN:
                ACTIVE.record_unknown_outcome(ID, recorded_at=NOW, reason_code=code)
            else:
                ACTIVE.record_terminal_failure(ID, failed_at=NOW, error_code=code)


@pytest.mark.parametrize(
    "job,count,short,minimum",
    [
        (JOB, 2, 120, 150),
        (FAILED, 1, 30, 60),
        (failed(T.RATE_LIMITED, seconds(600)), 1, 600, 630),
    ],
)
def test_cumulative_minimum(job: Job, count: int, short: int, minimum: int) -> None:
    def restore(delay: int) -> Job:
        bound = (NOW + seconds(delay)).replace(tzinfo=timezone(seconds(0), "zero"))
        return replace(
            job,
            consecutive_revalidation_deferrals=count,
            deferral_until=bound,
            next_attempt_at=bound,
        )

    with pytest.raises(INVALID):
        restore(short)
    for delay in (minimum, minimum + 900):
        restored = restore(delay)
        assert restored.deferral_until is not None
        assert restored.deferral_until == NOW + seconds(delay)
        assert restored.deferral_until.tzinfo is UTC
        assert (
            replace(restored, next_attempt_at=END - seconds(1)).deferral_until
            == restored.deferral_until
        )


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_expiry_auth_escalation(offset: int) -> None:
    at = END + seconds(offset)
    expected = Decision("DELIVERY_EXPIRED", requires_operational_escalation=True)
    assert evaluate_revalidation(JOB, at, R.SERVICE_AUTH_FAILED.classify()) == expected
    if offset >= 0:
        assert (
            evaluate_revalidation(failed(T.BOT_AUTH_FAILED), at, R.TIMEOUT.classify())
            == expected
        )


@pytest.mark.parametrize(
    "outcomes",
    [
        (T.INTERRUPTED,) * 2,
        (T.CONNECT_BEFORE_SEND,) * 5,
        (T.BOT_AUTH_FAILED,) * 5,
        (T.CONNECT_BEFORE_SEND,) * 3 + (T.INTERRUPTED,) * 2,
    ],
)
def test_terminal_precedence(outcomes: tuple[T, ...]) -> None:
    job = ACTIVE
    now = NOW
    for index, kind in enumerate(outcomes):
        active = job
        if index:
            planned = schedule(job, now)
            assert planned.next_attempt_at
            now = planned.next_attempt_at
            active = retry(planned, now)
        identity = active.attempts[-1].attempt_id
        failure = kind.classify()
        if failure.outcome is O.UNKNOWN:
            job = active.record_unknown_outcome(
                identity, recorded_at=now, reason_code=failure.code
            )
        else:
            job = active.record_recoverable_failure(
                identity, failed_at=now, error_code=failure.code
            )
    ambiguous = T.INTERRUPTED in outcomes
    exhausted = (
        "UNKNOWN_OUTCOME_BUDGET_EXHAUSTED" if ambiguous else "RETRY_BUDGET_EXHAUSTED"
    )
    for at, reason in [
        (END - seconds(1), exhausted),
        (END, "DELIVERY_EXPIRED"),
        (END + seconds(1), "DELIVERY_EXPIRED"),
    ]:
        expected = Decision(
            reason, requires_operational_escalation=T.BOT_AUTH_FAILED in outcomes
        )
        assert (
            evaluate_retry(job, at)
            == dispatch(job, at)
            == evaluate_revalidation(job, at, R.TIMEOUT.classify())
            == expected
        )
        assert evaluate_revalidation(
            job, at, R.SERVICE_AUTH_FAILED.classify()
        ) == Decision(reason, requires_operational_escalation=True)
        assert job.has_ambiguous_attempt is ambiguous
