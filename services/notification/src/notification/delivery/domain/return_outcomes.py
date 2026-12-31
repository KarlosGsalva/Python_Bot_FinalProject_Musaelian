"""Versioned return-outcome intent for attributable completed delivery attempts."""

from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, Final

from notification.delivery.domain import values
from notification.delivery.domain.attempt import DeliveryAttemptRecord
from notification.delivery.domain.lifecycle import NotificationDeliveryJob
from notification.delivery.domain.values import DeliveryOutcome

RETURN_OUTCOME_EVENT_TYPE: Final[str] = "notification.delivery.outcome.v1"

COMPLETED_ATTEMPT_RETURN_OUTCOMES: Final[tuple[DeliveryOutcome, ...]] = (
    DeliveryOutcome.ACKNOWLEDGED,
    DeliveryOutcome.RECOVERABLE_FAILURE,
    DeliveryOutcome.UNKNOWN,
    DeliveryOutcome.TERMINAL_FAILURE,
)


@dataclass(frozen=True, slots=True)
class ReturnOutcomeIntent:
    """NTF-01 E2 completed-attempt return-outcome intent without private payloads."""

    outcome_event_id: values.ReturnOutcomeEventId
    source_event_id: values.SourceEventId
    delivery_job_id: values.NotificationJobId
    attempt_id: values.DeliveryAttemptId
    category: values.NotificationCategory
    outcome_status: DeliveryOutcome
    recorded_at: datetime
    correlation_id: str | None = None

    event_type: ClassVar[Final[str]] = RETURN_OUTCOME_EVENT_TYPE
    proves_user_read: ClassVar[Final[bool]] = False
    read_state_known: ClassVar[Final[bool]] = False

    def __post_init__(self) -> None:
        values.require_type(self.outcome_event_id, values.ReturnOutcomeEventId)
        values.require_type(self.source_event_id, values.SourceEventId)
        values.require_type(self.delivery_job_id, values.NotificationJobId)
        values.require_type(self.attempt_id, values.DeliveryAttemptId)
        values.require_type(self.category, values.NotificationCategory)
        values.require_type(self.outcome_status, DeliveryOutcome)
        values.require(
            self.outcome_status in COMPLETED_ATTEMPT_RETURN_OUTCOMES,
            "Return outcome requires a completed attempt outcome",
        )
        object.__setattr__(self, "recorded_at", values.utc(self.recorded_at))
        if self.correlation_id is not None:
            values.require_machine_code(self.correlation_id)

    @property
    def proves_telegram_api_acceptance(self) -> bool:
        return self.outcome_status is DeliveryOutcome.ACKNOWLEDGED

    @property
    def is_outcome_unknown(self) -> bool:
        return self.outcome_status is DeliveryOutcome.UNKNOWN

    @property
    def is_known_failure(self) -> bool:
        return self.outcome_status in (
            DeliveryOutcome.RECOVERABLE_FAILURE,
            DeliveryOutcome.TERMINAL_FAILURE,
        )

    @property
    def is_terminal_attempt_failure(self) -> bool:
        return self.outcome_status is DeliveryOutcome.TERMINAL_FAILURE


def derive_attempt_return_outcome(
    job: NotificationDeliveryJob,
    attempt: DeliveryAttemptRecord,
    outcome_event_id: values.ReturnOutcomeEventId,
) -> ReturnOutcomeIntent:
    """Derive a versioned return-outcome intent from the job's latest attempt."""
    values.require_type(job, NotificationDeliveryJob)
    values.require_type(attempt, DeliveryAttemptRecord)
    values.require_type(outcome_event_id, values.ReturnOutcomeEventId)
    values.require(
        bool(job.attempts) and job.attempts[-1] == attempt,
        "Return outcome must reference the latest attempt",
    )
    values.require(
        attempt.outcome in COMPLETED_ATTEMPT_RETURN_OUTCOMES,
        "Return outcome requires a completed attempt outcome",
    )
    completed_at = attempt.completed_at
    if completed_at is None:
        raise values.NotificationValidationError(
            "Return outcome requires a completed attempt"
        )
    return ReturnOutcomeIntent(
        outcome_event_id=outcome_event_id,
        source_event_id=job.intent.source_event_id,
        delivery_job_id=job.job_id,
        attempt_id=attempt.attempt_id,
        category=job.intent.category,
        outcome_status=attempt.outcome,
        recorded_at=completed_at,
        correlation_id=job.intent.correlation_id,
    )
