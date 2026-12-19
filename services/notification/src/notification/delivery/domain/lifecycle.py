"""Immutable lifecycle of a logical notification delivery job."""

from dataclasses import dataclass, replace
from datetime import datetime
from typing import ClassVar, Final, Self

from notification.delivery.domain import attempt as history
from notification.delivery.domain import values
from notification.delivery.domain.attempt import DeliveryAttemptRecord as Attempt
from notification.delivery.domain.attempt import TelegramAcceptanceEvidence as Evidence
from notification.delivery.domain.values import DeliveryAttemptId as AttemptId
from notification.delivery.domain.values import DeliveryOutcome as Outcome
from notification.delivery.domain.values import at_or_after, require

_TERMINAL = (Outcome.ACKNOWLEDGED, Outcome.TERMINAL_FAILURE, Outcome.SUPPRESSED)


@dataclass(frozen=True, slots=True)
class NotificationDeliveryJob:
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

    def start_attempt(
        self,
        attempt_id: AttemptId,
        *,
        destination_id: values.TelegramDestinationId,
        started_at: datetime,
    ) -> Self:
        if not self.allows_initial_attempt:
            raise values.NotificationStateError("Initial attempt is unavailable")
        started_at = at_or_after(started_at, self.updated_at or self.accepted_at)
        channel = values.DeliveryChannel.TELEGRAM
        attempt = Attempt(
            attempt_id, 1, channel, destination_id, started_at, Outcome.IN_PROGRESS
        )
        return replace(
            self, status=attempt.outcome, attempts=(attempt,), updated_at=started_at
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
        self, attempt_id: AttemptId, *, failed_at: datetime, error_code: str
    ) -> Self:
        outcome = Outcome.RECOVERABLE_FAILURE
        return self._fail(attempt_id, outcome, failed_at, error_code)

    def record_unknown_outcome(
        self, attempt_id: AttemptId, *, recorded_at: datetime, reason_code: str
    ) -> Self:
        return self._fail(attempt_id, Outcome.UNKNOWN, recorded_at, reason_code)

    def record_terminal_failure(
        self, attempt_id: AttemptId, *, failed_at: datetime, error_code: str
    ) -> Self:
        return self._fail(attempt_id, Outcome.TERMINAL_FAILURE, failed_at, error_code)

    def suppress(self, *, suppressed_at: datetime, reason_code: str) -> Self:
        if self.status not in history.SUPPRESSIBLE_OUTCOMES:
            raise values.NotificationStateError("Delivery cannot be suppressed")
        updated = at_or_after(suppressed_at, self.updated_at or self.accepted_at)
        return replace(
            self,
            status=Outcome.SUPPRESSED,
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
            updated_at=updated,
        )
