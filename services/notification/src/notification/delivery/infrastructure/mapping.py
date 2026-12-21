"""Translate between domain snapshots and Core parameters or joined row mappings."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from notification.delivery.domain import values as v
from notification.delivery.domain.attempt import DeliveryAttemptRecord as Attempt
from notification.delivery.domain.attempt import TelegramAcceptanceEvidence
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure.tables import delivery_attempts, delivery_jobs

type Row = Mapping[str, Any]
type Parameters = dict[str, object]
_MICROSECOND = timedelta(microseconds=1)
_SNAPSHOT_COLUMNS = set(delivery_jobs.c.keys()) - {
    "locked_by",
    "lease_expires_at",
    "claim_version",
}


def _integer(value: int, *, bits: int = 64, minimum: int = 1) -> int:
    v.require(type(value) is int and minimum <= value < 2 ** (bits - 1))
    return value


def _terminal_at(job: Job) -> datetime | None:
    if job.acceptance_evidence is not None:
        return job.acceptance_evidence.acknowledged_at
    return job.suppressed_at or job.terminated_at


def job_insert_values(job: Job) -> Parameters:
    intent = job.intent
    return {
        "job_id": job.job_id.value,
        "source_event_id": intent.source_event_id.value,
        "source_event_type": intent.source_event_type,
        "category": intent.category.name,
        "recipient_user_id": intent.recipient_user_id.value,
        "target_entity_id": intent.target_entity_id.value,
        "content_version": _integer(intent.content_version, bits=32),
        "occurred_at": intent.occurred_at,
        "correlation_id": intent.correlation_id,
        "accepted_at": job.accepted_at,
        **job_update_values(job),
    }


def job_update_values(job: Job) -> Parameters:
    """Return mutable state. Version management belongs to the caller."""
    return {
        "status": job.status.name,
        "broker_delivery_acknowledged_at": job.broker_delivery_acknowledged_at,
        "terminal_reason_code": job.terminal_reason_code,
        "suppressed_at": job.suppressed_at,
        "terminated_at": job.terminated_at,
        "terminal_at": _terminal_at(job),
        "next_attempt_at": job.next_attempt_at,
        "consecutive_revalidation_deferrals": job.consecutive_revalidation_deferrals,
        "deferral_until": job.deferral_until,
        "updated_at": job.updated_at,
    }


def attempt_insert_values(job_id: v.NotificationJobId, attempt: Attempt) -> Parameters:
    return {
        "attempt_id": attempt.attempt_id.value,
        "job_id": job_id.value,
        "attempt_number": _integer(attempt.attempt_number, bits=32),
        "channel": attempt.channel.name,
        "destination_id": _integer(attempt.destination_id.value),
        "started_at": attempt.started_at,
        **attempt_completion_values(attempt),
    }


def attempt_completion_values(attempt: Attempt) -> Parameters:
    evidence = attempt.acceptance_evidence
    delay = attempt.retry_after
    return {
        "outcome": attempt.outcome.name,
        "completed_at": attempt.completed_at,
        "telegram_message_id": _integer(evidence.telegram_message_id.value)
        if evidence
        else None,
        "outcome_code": attempt.outcome_code,
        "retry_after_microseconds": (
            _integer(delay // _MICROSECOND, minimum=0) if delay is not None else None
        ),
    }


def _timestamp(value: datetime) -> datetime:
    v.require(type(value) is datetime and value.utcoffset() is not None)
    return value.astimezone(UTC)


def _optional(value: datetime | None) -> datetime | None:
    return _timestamp(value) if value is not None else None


def _intent(row: Row) -> v.LogicalNotificationIntent:
    return v.LogicalNotificationIntent(
        source_event_id=v.SourceEventId(row["source_event_id"]),
        source_event_type=row["source_event_type"],
        category=v.NotificationCategory[row["category"]],
        recipient_user_id=v.RecipientUserId(row["recipient_user_id"]),
        target_entity_id=v.TargetEntityId(row["target_entity_id"]),
        content_version=_integer(row["content_version"], bits=32),
        occurred_at=_timestamp(row["occurred_at"]),
        correlation_id=row["correlation_id"],
    )


def _retry_delay(micros: int | None) -> timedelta | None:
    if micros is None:
        return None
    return timedelta(microseconds=_integer(micros, minimum=0))


def _attempt(row: Row) -> Attempt:
    identity = v.DeliveryAttemptId(row["attempt_id"])
    destination = v.TelegramDestinationId(_integer(row["destination_id"]))
    channel = v.DeliveryChannel[row["channel"]]
    completed = _optional(row["completed_at"])
    message = row["telegram_message_id"]
    evidence = None
    if message is not None:
        evidence = TelegramAcceptanceEvidence(
            identity,
            destination,
            v.TelegramMessageId(_integer(message)),
            v.utc(completed),
            channel,
        )
    return Attempt(
        attempt_id=identity,
        attempt_number=row["attempt_number"],
        channel=channel,
        destination_id=destination,
        started_at=_timestamp(row["started_at"]),
        outcome=v.DeliveryOutcome[row["outcome"]],
        completed_at=completed,
        acceptance_evidence=evidence,
        outcome_code=row["outcome_code"],
        retry_after=_retry_delay(row["retry_after_microseconds"]),
    )


def _job(row: Row, attempts: tuple[Attempt, ...]) -> Job:
    return Job(
        job_id=v.NotificationJobId(row["job_id"]),
        intent=_intent(row),
        accepted_at=_timestamp(row["accepted_at"]),
        status=v.DeliveryOutcome[row["status"]],
        attempts=attempts,
        acceptance_evidence=attempts[-1].acceptance_evidence if attempts else None,
        broker_delivery_acknowledged_at=_optional(
            row["broker_delivery_acknowledged_at"]
        ),
        terminal_reason_code=row["terminal_reason_code"],
        suppressed_at=_optional(row["suppressed_at"]),
        terminated_at=_optional(row["terminated_at"]),
        next_attempt_at=_optional(row["next_attempt_at"]),
        consecutive_revalidation_deferrals=row["consecutive_revalidation_deferrals"],
        deferral_until=_optional(row["deferral_until"]),
        updated_at=_timestamp(row["updated_at"]),
    )


def restore_job(rows: Sequence[Row]) -> tuple[int, Job]:
    """Read one jobs LEFT JOIN attempts batch ordered by attempt_number."""
    v.require(bool(rows))
    row = rows[0]
    try:
        version = _integer(row["row_version"], bits=32)
        for other in rows[1:]:
            v.require(all(other[key] == row[key] for key in _SNAPSHOT_COLUMNS))
        if row["attempt_id"] is None:
            v.require(len(rows) == 1)
            fields = set(delivery_attempts.c.keys()) - {"job_id"}
            v.require(all(row.get(key) is None for key in fields))
            attempts = ()
        else:
            attempts = tuple(_attempt(item) for item in rows)
        job = _job(row, attempts)
        v.require(_optional(row["terminal_at"]) == _terminal_at(job))
        return version, job
    except KeyError, TypeError, OverflowError:
        raise v.NotificationValidationError("Invalid delivery row") from None
