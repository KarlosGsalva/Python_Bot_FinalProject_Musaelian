"""Observations from a single Telegram delivery attempt."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import ClassVar, Final

from notification.delivery.domain import values
from notification.delivery.domain.classification import validate_attempt_code
from notification.delivery.domain.values import DeliveryOutcome as Outcome
from notification.delivery.domain.values import require, require_type


@dataclass(frozen=True, slots=True)
class TelegramAcceptanceEvidence:
    attempt_id: values.DeliveryAttemptId
    destination_id: values.TelegramDestinationId = field(repr=False)
    telegram_message_id: values.TelegramMessageId
    acknowledged_at: datetime
    channel: values.DeliveryChannel = values.DeliveryChannel.TELEGRAM

    proves_api_acceptance: ClassVar[Final[bool]] = True
    proves_user_read: ClassVar[Final[bool]] = False
    read_state_known: ClassVar[Final[bool]] = False

    def __post_init__(self) -> None:
        values.require_type(self.attempt_id, values.DeliveryAttemptId)
        values.require_type(self.destination_id, values.TelegramDestinationId)
        values.require_type(self.telegram_message_id, values.TelegramMessageId)
        values.require_type(self.channel, values.DeliveryChannel)
        object.__setattr__(self, "acknowledged_at", values.utc(self.acknowledged_at))


@dataclass(frozen=True, slots=True)
class DeliveryAttemptRecord:
    attempt_id: values.DeliveryAttemptId
    attempt_number: int
    channel: values.DeliveryChannel
    destination_id: values.TelegramDestinationId = field(repr=False)
    started_at: datetime
    outcome: Outcome
    completed_at: datetime | None = None
    acceptance_evidence: TelegramAcceptanceEvidence | None = None
    outcome_code: str | None = None
    retry_after: timedelta | None = None

    def __post_init__(self) -> None:
        values.require_type(self.attempt_id, values.DeliveryAttemptId)
        values.require_positive_int(self.attempt_number)
        values.require_type(self.channel, values.DeliveryChannel)
        values.require_type(self.destination_id, values.TelegramDestinationId)
        values.require_type(self.outcome, Outcome)
        started_at = values.utc(self.started_at)
        object.__setattr__(self, "started_at", started_at)
        evidence, code = self.acceptance_evidence, self.outcome_code
        require(self.outcome not in (Outcome.PENDING, Outcome.SUPPRESSED))
        if self.retry_after is not None:
            require(self.outcome is Outcome.RECOVERABLE_FAILURE)
            require(code == "TELEGRAM_RATE_LIMITED")
            require_type(self.retry_after, timedelta)
            require(self.retry_after >= timedelta(0))
        if self.outcome is Outcome.IN_PROGRESS:
            require(self.completed_at is None and evidence is None and code is None)
            return
        completed = values.at_or_after(self.completed_at, started_at)
        object.__setattr__(self, "completed_at", completed)
        if self.outcome is Outcome.ACKNOWLEDGED:
            self._validate_evidence(completed)
        else:
            require(evidence is None, "Unexpected acceptance evidence")
            values.require_machine_code(code)
            validate_attempt_code(code, self.outcome)

    def _validate_evidence(self, completed: datetime) -> None:
        evidence = self.acceptance_evidence
        if type(evidence) is not TelegramAcceptanceEvidence:
            raise values.NotificationValidationError("Invalid acceptance evidence")
        require(evidence.attempt_id == self.attempt_id, "Invalid evidence identity")
        require(evidence.destination_id == self.destination_id)
        require(evidence.channel is self.channel, "Invalid evidence channel")
        require(evidence.acknowledged_at == completed, "Invalid evidence timestamp")
        require(self.outcome_code is None, "Unexpected acceptance code")


RETRY_DECISION_OUTCOMES = (Outcome.RECOVERABLE_FAILURE, Outcome.UNKNOWN)
SUPPRESSIBLE_OUTCOMES = (Outcome.PENDING, *RETRY_DECISION_OUTCOMES)


def validate_history(
    attempts: tuple[DeliveryAttemptRecord, ...],
    accepted: datetime,
    status: Outcome,
    evidence: TelegramAcceptanceEvidence | None,
    reason: str | None,
) -> datetime:
    require_type(attempts, tuple)
    seen: set[values.DeliveryAttemptId] = set()
    preceding = Outcome.PENDING
    latest = accepted
    for number, attempt in enumerate(attempts, 1):
        require_type(attempt, DeliveryAttemptRecord)
        require(preceding in SUPPRESSIBLE_OUTCOMES, "Invalid preceding outcome")
        require(attempt.attempt_number == number, "Invalid attempt sequence")
        require(attempt.attempt_id not in seen, "Duplicate attempt identity")
        require(attempt.started_at >= latest, "Invalid attempt timestamp")
        seen.add(attempt.attempt_id)
        preceding = attempt.outcome
        latest = attempt.completed_at or attempt.started_at
    last = attempts[-1] if attempts else None
    _validate_job_outcome(last, status, evidence, reason)
    return latest


def _validate_job_outcome(
    last: DeliveryAttemptRecord | None,
    status: Outcome,
    evidence: TelegramAcceptanceEvidence | None,
    reason: str | None,
) -> None:
    outcome = last.outcome if last else Outcome.PENDING
    expected_evidence = last.acceptance_evidence if last else None
    require_type(evidence, type(expected_evidence))
    require(evidence == expected_evidence, "Invalid job acceptance evidence")
    if status is Outcome.SUPPRESSED or (
        status is Outcome.TERMINAL_FAILURE and outcome in SUPPRESSIBLE_OUTCOMES
    ):
        require(outcome in SUPPRESSIBLE_OUTCOMES, "Invalid terminal history")
        values.require_machine_code(reason)
    else:
        require(status is outcome, "Status conflicts with attempt history")
        expected = (
            last.outcome_code if last and status is Outcome.TERMINAL_FAILURE else None
        )
        require_type(reason, type(expected))
        require(reason == expected, "Invalid terminal reason")
