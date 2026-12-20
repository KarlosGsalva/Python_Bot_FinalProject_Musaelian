"""Reconstruction invariants and derived facts for immutable delivery histories."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import pairwise
from typing import ClassVar, Final, Self

from notification.delivery.domain import attempt as history
from notification.delivery.domain import values
from notification.delivery.domain.attempt import DeliveryAttemptRecord as Attempt
from notification.delivery.domain.attempt import TelegramAcceptanceEvidence as Evidence
from notification.delivery.domain.policy import policy_for
from notification.delivery.domain.values import DeliveryOutcome as Outcome
from notification.delivery.domain.values import at_or_after, require

_TERMINAL = (Outcome.ACKNOWLEDGED, Outcome.TERMINAL_FAILURE, Outcome.SUPPRESSED)


@dataclass(frozen=True, slots=True)
class DeliveryState:
    job_id: values.NotificationJobId
    intent: values.LogicalNotificationIntent
    accepted_at: datetime
    status: Outcome = Outcome.PENDING
    attempts: tuple[Attempt, ...] = ()
    acceptance_evidence: Evidence | None = None
    broker_delivery_acknowledged_at: datetime | None = None
    terminal_reason_code: str | None = None
    updated_at: datetime | None = None
    suppressed_at: datetime | None = None

    terminated_at: datetime | None = None
    next_attempt_at: datetime | None = None
    consecutive_revalidation_deferrals: int = 0
    deferral_until: datetime | None = None

    can_retry_for_unknown_read_state: ClassVar[Final[bool]] = False

    def __post_init__(self) -> None:
        values.require_type(self.job_id, values.NotificationJobId)
        values.require_type(self.intent, values.LogicalNotificationIntent)
        values.require_type(self.status, Outcome)
        accepted = values.utc(self.accepted_at)
        object.__setattr__(self, "accepted_at", accepted)
        latest = history.validate_history(
            self.attempts,
            accepted,
            self.status,
            self.acceptance_evidence,
            self.terminal_reason_code,
        )
        latest = self._validate_schedule(latest)
        if self.status is Outcome.SUPPRESSED:
            latest = at_or_after(self.suppressed_at, latest)
            object.__setattr__(self, "suppressed_at", latest)
        else:
            require(self.suppressed_at is None, "Unexpected suppression time")
        broker_ack = self.broker_delivery_acknowledged_at
        if broker_ack is not None:
            broker_ack = at_or_after(broker_ack, accepted)
            object.__setattr__(self, "broker_delivery_acknowledged_at", broker_ack)
        updated = accepted if self.updated_at is None else values.utc(self.updated_at)
        require(updated >= max(latest, broker_ack or accepted), "Regressed update")
        object.__setattr__(self, "updated_at", updated)

    @property
    def has_broker_delivery_acknowledgement(self) -> bool:
        return self.broker_delivery_acknowledged_at is not None

    @property
    def is_telegram_acknowledged(self) -> bool:
        return self.status is Outcome.ACKNOWLEDGED

    @property
    def is_terminal(self) -> bool:
        return self.status in _TERMINAL

    @property
    def allows_initial_attempt(self) -> bool:
        return self.status is Outcome.PENDING and not self.attempts

    @property
    def is_outcome_unknown(self) -> bool:
        return self.status is Outcome.UNKNOWN

    @property
    def has_ambiguous_attempt(self) -> bool:
        return any(attempt.outcome is Outcome.UNKNOWN for attempt in self.attempts)

    @property
    def is_definite_failure(self) -> bool:
        failures = (Outcome.RECOVERABLE_FAILURE, Outcome.TERMINAL_FAILURE)
        return self.status in failures and not self.has_ambiguous_attempt

    @property
    def requires_retry_policy_decision(self) -> bool:
        return self.status in history.RETRY_DECISION_OUTCOMES

    @property
    def expires_at(self) -> datetime:
        return self.accepted_at + policy_for(self.intent.category).expiry_window

    def exhaustion(self) -> str | None:
        policy = policy_for(self.intent.category)
        used = self.ambiguous_retries_used
        if self.is_outcome_unknown and used >= policy.max_ambiguous_retries:
            return "UNKNOWN_OUTCOME_BUDGET_EXHAUSTED"
        if self.attempt_count >= policy.max_total_attempts:
            return "RETRY_BUDGET_EXHAUSTED"
        return None

    def retry_delay(self, attempt: Attempt) -> timedelta:
        policy = policy_for(self.intent.category)
        delay = policy.retry_delays[attempt.attempt_number - 1]
        return max(delay, attempt.retry_after or delay)

    def _validate_bounds(self, latest: datetime) -> None:
        policy = policy_for(self.intent.category)
        require(self.attempt_count <= policy.max_total_attempts)
        require(self.ambiguous_retries_used <= policy.max_ambiguous_retries)
        require(all(a.started_at < self.expires_at for a in self.attempts))
        for prev, curr in pairwise(self.attempts):
            elapsed = curr.started_at - values.utc(prev.completed_at)
            require(elapsed >= self.retry_delay(prev))
        count = self.consecutive_revalidation_deferrals
        require(type(count) is int and 0 <= count <= policy.max_revalidation_deferrals)
        active = self.status in history.SUPPRESSIBLE_OUTCOMES
        require((self.deferral_until is not None) == (active and count > 0))
        if self.next_attempt_at is None:
            require(self.deferral_until is None)
            return
        scheduled = at_or_after(self.next_attempt_at, latest)
        require(active and not self.exhaustion() and scheduled < self.expires_at)
        base_retry = (
            self.retry_delay(self.attempts[-1]) if self.attempts else timedelta(0)
        )
        require(scheduled - latest >= base_retry)
        if count:
            bound = at_or_after(self.deferral_until, latest)
            object.__setattr__(self, "deferral_until", bound)
            delays = policy.revalidation_deferral_delays[:count]
            min_total = base_retry + sum(delays, timedelta(0))
            require(bound - latest >= min_total)
            require(scheduled >= bound)
        object.__setattr__(self, "next_attempt_at", scheduled)

    def _validate_schedule(self, latest: datetime) -> datetime:
        self._validate_bounds(latest)
        count = self.consecutive_revalidation_deferrals
        if self.status not in history.SUPPRESSIBLE_OUTCOMES:
            require(count == 0 or self.status is Outcome.TERMINAL_FAILURE)
        if self.status is not Outcome.TERMINAL_FAILURE:
            require(self.terminated_at is None)
            return latest
        terminated = at_or_after(self.terminated_at, latest)
        if self.attempts and self.attempts[-1].outcome is Outcome.TERMINAL_FAILURE:
            require(terminated == latest and count == 0)
        object.__setattr__(self, "terminated_at", terminated)
        return terminated

    @property
    def attempt_count(self) -> int:
        return len(self.attempts)

    @property
    def ambiguous_retries_used(self) -> int:
        return sum(a.outcome is Outcome.UNKNOWN for a in self.attempts[:-1])

    def record_broker_delivery_acknowledgement(
        self, *, acknowledged_at: datetime
    ) -> Self:
        """Keep the update time at least as recent as either delivery fact."""
        ack = values.utc(acknowledged_at)
        if self.broker_delivery_acknowledged_at == ack:
            return self
        if self.has_broker_delivery_acknowledgement:
            raise values.NotificationStateError("Broker ack already recorded")
        updated = max(self.updated_at or self.accepted_at, ack)
        return replace(self, broker_delivery_acknowledged_at=ack, updated_at=updated)

    def terminate(self, *, terminated_at: datetime, reason_code: str) -> Self:
        values.require_state(self.status in history.SUPPRESSIBLE_OUTCOMES)
        updated = at_or_after(terminated_at, self.updated_at or self.accepted_at)
        return replace(
            self,
            status=Outcome.TERMINAL_FAILURE,
            terminated_at=updated,
            updated_at=updated,
            terminal_reason_code=reason_code,
            next_attempt_at=None,
            deferral_until=None,
        )
