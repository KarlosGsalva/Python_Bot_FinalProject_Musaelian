"""Worker outcomes and pure state transitions for delivery orchestration."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum, auto

from notification.delivery.domain import attempt as a
from notification.delivery.domain import decisions
from notification.delivery.domain import values as v
from notification.delivery.domain.classification import Failure, RevalidationFailure
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.domain.return_outcomes import (
    ReturnOutcomeIntent,
    derive_attempt_return_outcome,
)
from notification.delivery.domain.values import DeliveryOutcome as Outcome

_REVAL_CODES = frozenset(kind.classify().code for kind in RevalidationFailure)


class WorkerOutcomeKind(StrEnum):
    ALREADY_TERMINAL = auto()
    ALREADY_IN_PROGRESS = auto()
    NOT_DUE_YET = auto()
    DEFERRED = auto()
    SUPPRESSED = auto()
    ACKNOWLEDGED = auto()
    RECOVERABLE_FAILURE_SCHEDULED = auto()
    UNKNOWN_SCHEDULED = auto()
    TERMINAL_FAILURE = auto()


_K = WorkerOutcomeKind
_R = _K.RECOVERABLE_FAILURE_SCHEDULED
_SCHEDULED = (_K.NOT_DUE_YET, _K.DEFERRED, _R, _K.UNKNOWN_SCHEDULED)
_EXACT_STATUS = {
    _K.ALREADY_IN_PROGRESS: Outcome.IN_PROGRESS,
    _K.SUPPRESSED: Outcome.SUPPRESSED,
    _K.ACKNOWLEDGED: Outcome.ACKNOWLEDGED,
    _R: Outcome.RECOVERABLE_FAILURE,
    _K.UNKNOWN_SCHEDULED: Outcome.UNKNOWN,
    _K.TERMINAL_FAILURE: Outcome.TERMINAL_FAILURE,
}


@dataclass(frozen=True, slots=True)
class ProcessDeliveryResult:
    kind: WorkerOutcomeKind
    job: Job
    attempt: a.DeliveryAttemptRecord | None = None
    next_attempt_at: datetime | None = None
    revalidation_failure_code: str | None = None
    requires_operational_escalation: bool = False
    is_ambiguous_retry: bool = False
    duplicate_risk_accepted: bool = False
    return_outcome: ReturnOutcomeIntent | None = None

    def __post_init__(self) -> None:
        v.require_type(self.kind, WorkerOutcomeKind)
        v.require_type(self.job, Job)
        v.require_type(self.requires_operational_escalation, bool)
        v.require_type(self.is_ambiguous_retry, bool)
        v.require(self.duplicate_risk_accepted is self.is_ambiguous_retry)
        if self.next_attempt_at is not None:
            object.__setattr__(self, "next_attempt_at", v.utc(self.next_attempt_at))
        if self.attempt is not None:
            v.require_type(self.attempt, a.DeliveryAttemptRecord)
            v.require(bool(self.job.attempts) and self.attempt == self.job.attempts[-1])
        _validate_result(self)
        _validate_return_outcome(self)


def _validate_return_outcome(result: ProcessDeliveryResult) -> None:
    fact = result.return_outcome
    if fact is None:
        return
    v.require_type(fact, ReturnOutcomeIntent)
    v.require(
        result.kind in (_K.ACKNOWLEDGED, _R, _K.UNKNOWN_SCHEDULED, _K.TERMINAL_FAILURE)
    )
    attempt = result.attempt
    if attempt is None:
        raise v.NotificationValidationError(
            "Return outcome requires a completed attempt"
        )
    v.require(
        fact
        == derive_attempt_return_outcome(result.job, attempt, fact.outcome_event_id)
    )


def _status_matches(r: ProcessDeliveryResult) -> bool:
    s = r.job.status
    if r.kind is _K.ALREADY_TERMINAL:
        return r.job.is_terminal
    if r.kind in (_K.NOT_DUE_YET, _K.DEFERRED):
        return s in a.SUPPRESSIBLE_OUTCOMES and (
            r.kind is _K.NOT_DUE_YET or r.job.consecutive_revalidation_deferrals > 0
        )
    return s is _EXACT_STATUS[r.kind]


def _expected_escalation(r: ProcessDeliveryResult) -> bool:
    j, code = r.job, r.revalidation_failure_code
    reval_auth = code == "REVALIDATION_SERVICE_AUTH_FAILED"
    last = j.attempts[-1].outcome_code if j.attempts else None
    bot_auth = last == "TELEGRAM_BOT_AUTH_FAILED"
    if r.kind is _K.DEFERRED:
        return reval_auth
    if r.kind is _R:
        return bot_auth
    if r.kind is not _K.TERMINAL_FAILURE:
        return False
    reason = j.terminal_reason_code
    expired = reason == "DELIVERY_EXPIRED" and v.utc(j.terminated_at) >= j.expires_at
    direct = code is None or reason == "RETRY_BUDGET_EXHAUSTED" or expired
    return reval_auth or (bot_auth and direct)


def _validate_result(r: ProcessDeliveryResult) -> None:
    v.require(_status_matches(r))
    v.require(r.is_ambiguous_retry is (r.kind is _K.UNKNOWN_SCHEDULED))
    v.require(r.requires_operational_escalation is _expected_escalation(r))
    due = r.job.next_attempt_at if r.kind in _SCHEDULED else None
    v.require(
        r.next_attempt_at == due and (r.kind not in _SCHEDULED or due is not None)
    )
    code = r.revalidation_failure_code
    if r.kind is _K.TERMINAL_FAILURE:
        if r.job.attempts and r.job.attempts[-1].outcome is Outcome.TERMINAL_FAILURE:
            v.require(r.attempt is not None and code is None)
        else:
            v.require(code is None or (code in _REVAL_CODES and r.attempt is None))
        return
    if r.kind in (_K.ACKNOWLEDGED, _R, _K.UNKNOWN_SCHEDULED):
        v.require(
            r.attempt is not None and r.attempt.outcome is r.job.status and code is None
        )
        return
    v.require(r.attempt is None)
    v.require(code in _REVAL_CODES if r.kind is _K.DEFERRED else code is None)


def _from_decision(
    kind: WorkerOutcomeKind,
    job: Job,
    d: decisions.Decision,
    att: a.DeliveryAttemptRecord | None = None,
    reval_code: str | None = None,
) -> ProcessDeliveryResult:
    return ProcessDeliveryResult(
        kind,
        job,
        att,
        d.next_attempt_at,
        reval_code,
        d.requires_operational_escalation,
        d.is_ambiguous_retry,
        d.duplicate_risk_accepted,
    )


def terminate_job(
    job: Job,
    now: datetime,
    d: decisions.Decision,
    att: a.DeliveryAttemptRecord | None = None,
    reval_code: str | None = None,
) -> ProcessDeliveryResult:
    assert d.reason_code is not None
    ended = job.terminate(terminated_at=now, reason_code=d.reason_code)
    return _from_decision(_K.TERMINAL_FAILURE, ended, d, att, reval_code)


def settle_retry(
    job: Job, now: datetime, failure: Failure | None = None
) -> ProcessDeliveryResult:
    d = decisions.evaluate_retry(job, now, failure)
    if d.reason_code is not None:
        return terminate_job(job, now, d, job.attempts[-1])
    assert d.next_attempt_at is not None
    sched = job.schedule_retry(next_attempt_at=d.next_attempt_at, recorded_at=now)
    kind = _K.UNKNOWN_SCHEDULED if job.is_outcome_unknown else _R
    return _from_decision(kind, sched, d, sched.attempts[-1])


def settle_revalidation(
    job: Job, now: datetime, failure: Failure
) -> ProcessDeliveryResult:
    d = decisions.evaluate_revalidation(job, now, failure)
    if d.not_due_yet:
        return ProcessDeliveryResult(_K.NOT_DUE_YET, job, None, job.next_attempt_at)
    if d.reason_code is not None:
        return terminate_job(job, now, d, reval_code=failure.code)
    assert d.next_attempt_at is not None
    deferred = job.record_revalidation_deferral(
        next_attempt_at=d.next_attempt_at,
        recorded_at=now,
        deferral_count=d.deferral_count,
        failure=failure,
        decision=d,
    )
    return _from_decision(_K.DEFERRED, deferred, d, reval_code=failure.code)


def settle_send_failure(
    job: Job,
    att_id: v.DeliveryAttemptId,
    f: Failure,
    at: datetime,
    decision_at: datetime,
) -> tuple[tuple[Job, ...], ProcessDeliveryResult]:
    if f.outcome is Outcome.TERMINAL_FAILURE:
        ended = job.record_terminal_failure(att_id, failed_at=at, error_code=f.code)
        res = ProcessDeliveryResult(_K.TERMINAL_FAILURE, ended, ended.attempts[-1])
        return (ended,), res
    if f.outcome is Outcome.RECOVERABLE_FAILURE:
        rec = job.record_recoverable_failure(
            att_id, failed_at=at, error_code=f.code, retry_after=f.retry_after
        )
    else:
        rec = job.record_unknown_outcome(att_id, recorded_at=at, reason_code=f.code)
    res = settle_retry(rec, decision_at, f)
    return (rec, res.job), res
