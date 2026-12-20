"""Immutable lifecycle of a logical notification delivery job."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Self

from notification.delivery.domain import attempt as history
from notification.delivery.domain import decisions, values
from notification.delivery.domain.attempt import DeliveryAttemptRecord as Attempt
from notification.delivery.domain.attempt import TelegramAcceptanceEvidence as Evidence
from notification.delivery.domain.classification import Failure
from notification.delivery.domain.state import DeliveryState
from notification.delivery.domain.values import DeliveryAttemptId as AttemptId
from notification.delivery.domain.values import DeliveryOutcome as Outcome
from notification.delivery.domain.values import at_or_after, require, require_state


@dataclass(frozen=True, slots=True)
class NotificationDeliveryJob(DeliveryState):
    def start_attempt(
        self,
        attempt_id: AttemptId,
        *,
        destination_id: values.TelegramDestinationId,
        started_at: datetime,
    ) -> Self:
        require_state(self.allows_initial_attempt)
        result = decisions.dispatch(self, started_at)
        require_state(isinstance(result, decisions.DispatchAuthorization))
        return self._start(attempt_id, destination_id, started_at)

    def start_retry_attempt(
        self,
        attempt_id: AttemptId,
        *,
        destination_id: values.TelegramDestinationId,
        started_at: datetime,
        authorization: decisions.DispatchAuthorization,
    ) -> Self:
        require_state(self.requires_retry_policy_decision)
        values.require_type(authorization, decisions.DispatchAuthorization)
        result = decisions.dispatch(self, started_at)
        require_state(isinstance(result, decisions.DispatchAuthorization))
        require(authorization == result)
        return self._start(attempt_id, destination_id, started_at)

    def _start(
        self,
        attempt_id: AttemptId,
        destination_id: values.TelegramDestinationId,
        started_at: datetime,
    ) -> Self:
        started_at = at_or_after(started_at, self.updated_at or self.accepted_at)
        attempt = Attempt(
            attempt_id,
            self.attempt_count + 1,
            values.DeliveryChannel.TELEGRAM,
            destination_id,
            started_at,
            Outcome.IN_PROGRESS,
        )
        return replace(
            self,
            status=attempt.outcome,
            attempts=(*self.attempts, attempt),
            updated_at=started_at,
            next_attempt_at=None,
            consecutive_revalidation_deferrals=0,
            deferral_until=None,
        )

    def schedule_retry(
        self, *, next_attempt_at: datetime, recorded_at: datetime
    ) -> Self:
        require_state(self.next_attempt_at is None)
        decision = decisions.evaluate_retry(self, recorded_at)
        return self._schedule(next_attempt_at, recorded_at, decision)

    def record_revalidation_deferral(
        self,
        *,
        next_attempt_at: datetime,
        recorded_at: datetime,
        deferral_count: int,
        failure: Failure,
        decision: decisions.Decision,
    ) -> Self:
        expected = decisions.evaluate_revalidation(self, recorded_at, failure)
        require_state(expected.next_attempt_at is not None)
        values.require_type(decision, decisions.Decision)
        require(decision == expected)
        values.require_type(deferral_count, int)
        require(deferral_count == self.consecutive_revalidation_deferrals + 1)
        return self._schedule(next_attempt_at, recorded_at, expected)

    def _schedule(
        self, due: datetime, recorded: datetime, decision: decisions.Decision
    ) -> Self:
        minimum = decision.next_attempt_at
        require_state(minimum is not None and values.utc(due) < self.expires_at)
        at_or_after(due, values.utc(minimum))
        return replace(
            self,
            updated_at=recorded,
            next_attempt_at=due,
            deferral_until=minimum if decision.deferral_count else None,
            consecutive_revalidation_deferrals=decision.deferral_count,
        )

    def record_telegram_acknowledgement(
        self,
        attempt_id: AttemptId,
        *,
        telegram_message_id: values.TelegramMessageId,
        acknowledged_at: datetime,
    ) -> Self:
        attempt = self._active_attempt(attempt_id)
        evidence = Evidence(
            attempt_id, attempt.destination_id, telegram_message_id, acknowledged_at
        )
        finished = replace(
            attempt,
            outcome=Outcome.ACKNOWLEDGED,
            completed_at=evidence.acknowledged_at,
            acceptance_evidence=evidence,
        )
        return self._finish(finished)

    def record_recoverable_failure(
        self,
        attempt_id: AttemptId,
        *,
        failed_at: datetime,
        error_code: str,
        retry_after: timedelta | None = None,
    ) -> Self:
        finished = replace(
            self._active_attempt(attempt_id),
            outcome=Outcome.RECOVERABLE_FAILURE,
            completed_at=failed_at,
            outcome_code=error_code,
            retry_after=retry_after,
        )
        return self._finish(finished)

    def record_unknown_outcome(
        self, attempt_id: AttemptId, *, recorded_at: datetime, reason_code: str
    ) -> Self:
        return self._fail(attempt_id, Outcome.UNKNOWN, recorded_at, reason_code)

    def record_terminal_failure(
        self, attempt_id: AttemptId, *, failed_at: datetime, error_code: str
    ) -> Self:
        return self._fail(attempt_id, Outcome.TERMINAL_FAILURE, failed_at, error_code)

    def suppress(self, *, suppressed_at: datetime, reason_code: str) -> Self:
        require_state(self.status in history.SUPPRESSIBLE_OUTCOMES)
        updated = at_or_after(suppressed_at, self.updated_at or self.accepted_at)
        return replace(
            self,
            status=Outcome.SUPPRESSED,
            next_attempt_at=None,
            consecutive_revalidation_deferrals=0,
            deferral_until=None,
            suppressed_at=updated,
            updated_at=updated,
            terminal_reason_code=reason_code,
        )

    def _active_attempt(self, attempt_id: AttemptId) -> Attempt:
        values.require_type(attempt_id, AttemptId)
        if self.status is Outcome.IN_PROGRESS:
            attempt = self.attempts[-1]
            if attempt.attempt_id == attempt_id:
                return attempt
        raise values.NotificationStateError("No matching active attempt")

    def _fail(
        self, attempt_id: AttemptId, outcome: Outcome, at: datetime, code: str
    ) -> Self:
        attempt = self._active_attempt(attempt_id)
        return self._finish(
            replace(attempt, outcome=outcome, completed_at=at, outcome_code=code)
        )

    def _finish(self, attempt: Attempt) -> Self:
        observed = attempt.completed_at or attempt.started_at
        updated = max(self.updated_at or self.accepted_at, observed)
        outcome = attempt.outcome
        reason = attempt.outcome_code if outcome is Outcome.TERMINAL_FAILURE else None
        return replace(
            self,
            status=outcome,
            attempts=(*self.attempts[:-1], attempt),
            acceptance_evidence=attempt.acceptance_evidence,
            terminal_reason_code=reason,
            terminated_at=observed if outcome is Outcome.TERMINAL_FAILURE else None,
            updated_at=updated,
        )
