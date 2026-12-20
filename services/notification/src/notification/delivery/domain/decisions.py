"""Delivery decisions evaluated against immutable job history."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from notification.delivery.domain import values
from notification.delivery.domain.attempt import SUPPRESSIBLE_OUTCOMES
from notification.delivery.domain.classification import Failure
from notification.delivery.domain.policy import policy_for
from notification.delivery.domain.state import DeliveryState
from notification.delivery.domain.values import require, require_state, require_type


@dataclass(frozen=True, slots=True)
class Decision:
    reason_code: str | None = None
    next_attempt_at: datetime | None = None
    requires_operational_escalation: bool = False
    not_due_yet: bool = False
    deferral_count: int = 0
    is_ambiguous_retry: bool = False
    duplicate_risk_accepted: bool = False


@dataclass(frozen=True, slots=True)
class DispatchAuthorization:
    job_id: values.NotificationJobId
    attempt_number: int
    expires_at: datetime
    is_ambiguous_retry: bool
    duplicate_risk_accepted: bool

    def __post_init__(self) -> None:
        require_type(self.job_id, values.NotificationJobId)
        require(type(self.attempt_number) is int and self.attempt_number > 0)
        require_type(self.is_ambiguous_retry, bool)
        require(self.duplicate_risk_accepted is self.is_ambiguous_retry)
        object.__setattr__(self, "expires_at", values.utc(self.expires_at))


def _schedule(
    job: DeliveryState, now: datetime, delay: timedelta, escalate: bool, count: int = 0
) -> Decision:
    if delay >= job.expires_at - now:
        return Decision("DELIVERY_EXPIRED", requires_operational_escalation=escalate)
    ambiguous = count == 0 and job.is_outcome_unknown
    return Decision(
        next_attempt_at=now + delay,
        deferral_count=count,
        is_ambiguous_retry=ambiguous,
        duplicate_risk_accepted=ambiguous,
        requires_operational_escalation=escalate,
    )


def _terminal_reason(job: DeliveryState, now: datetime) -> str | None:
    if now >= job.expires_at:
        return "DELIVERY_EXPIRED"
    return job.exhaustion()


def evaluate_retry(
    job: DeliveryState, now: datetime, failure: Failure | None = None
) -> Decision:
    require_state(job.requires_retry_policy_decision)
    now = values.at_or_after(now, job.updated_at or job.accepted_at)
    last = job.attempts[-1]
    if failure is not None:
        require_type(failure, Failure)
        require(failure.outcome is job.status and failure.code == last.outcome_code)
        require(failure.retry_after == last.retry_after)
    escalate = last.outcome_code == "TELEGRAM_BOT_AUTH_FAILED"
    if reason := _terminal_reason(job, now):
        return Decision(reason, requires_operational_escalation=escalate)
    return _schedule(job, now, job.retry_delay(last), escalate)


def dispatch(job: DeliveryState, now: datetime) -> Decision | DispatchAuthorization:
    require_state(job.status in SUPPRESSIBLE_OUTCOMES)
    now = values.at_or_after(now, job.updated_at or job.accepted_at)
    if reason := _terminal_reason(job, now):
        escalate = (
            bool(job.attempts)
            and job.attempts[-1].outcome_code == "TELEGRAM_BOT_AUTH_FAILED"
        )
        return Decision(reason, requires_operational_escalation=escalate)
    require_state(job.allows_initial_attempt or job.next_attempt_at is not None)
    if job.next_attempt_at and now < job.next_attempt_at:
        return Decision(not_due_yet=True)
    return DispatchAuthorization(
        job.job_id,
        job.attempt_count + 1,
        job.expires_at,
        job.is_outcome_unknown,
        job.is_outcome_unknown,
    )


def evaluate_revalidation(
    job: DeliveryState, now: datetime, failure: Failure
) -> Decision:
    require_type(failure, Failure)
    require(failure.outcome is None)
    result = dispatch(job, now)
    if isinstance(result, Decision):
        if result.reason_code and failure.requires_operational_escalation:
            return replace(result, requires_operational_escalation=True)
        return result
    policy = policy_for(job.intent.category)
    count = job.consecutive_revalidation_deferrals + 1
    escalate = failure.requires_operational_escalation
    if count > policy.max_revalidation_deferrals:
        return Decision(
            "REVALIDATION_UNAVAILABLE_EXHAUSTED",
            requires_operational_escalation=escalate,
        )
    delay = policy.revalidation_deferral_delays[count - 1]
    delay = max(delay, failure.retry_after or delay)
    return _schedule(job, values.utc(now), delay, escalate, count)
