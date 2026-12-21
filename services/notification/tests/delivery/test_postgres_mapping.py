"""SQL parameter, reconstruction and snapshot contracts without database I/O."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest

from notification.delivery.application.ports import ConcurrentNotificationUpdateError
from notification.delivery.domain import values as v
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.infrastructure import mapping, tables
from notification.delivery.infrastructure.validation import validate_progression

NOW = datetime(2026, 12, 21, tzinfo=UTC)
LATER = NOW + timedelta(seconds=1)
DUE = NOW + timedelta(hours=2)
LATE = DUE + timedelta(minutes=10)
LIMIT = 2**63 - 1
CATEGORY = v.NotificationCategory.LISTING_MODERATION_REJECTED
INTENT = v.LogicalNotificationIntent(
    v.SourceEventId(UUID(int=1)),
    CATEGORY.value,
    CATEGORY,
    v.RecipientUserId(UUID(int=2)),
    v.TargetEntityId(UUID(int=3)),
    2**31 - 1,
    LATER,
    "trace-1",
)
JOB = Job(v.NotificationJobId(UUID(int=4)), INTENT, NOW)
ID = v.DeliveryAttemptId(UUID(int=5))
OTHER = v.DeliveryAttemptId(UUID(int=6))
DEST = v.TelegramDestinationId(LIMIT)
ACTIVE = JOB.start_attempt(ID, destination_id=DEST, started_at=NOW)
ACK = ACTIVE.record_telegram_acknowledgement(
    ID, telegram_message_id=v.TelegramMessageId(LIMIT), acknowledged_at=LATER
)
FAILED = ACTIVE.record_recoverable_failure(
    ID,
    failed_at=LATER,
    error_code="TELEGRAM_RATE_LIMITED",
    retry_after=timedelta(microseconds=123),
)
UNKNOWN = ACTIVE.record_unknown_outcome(ID, recorded_at=LATER, reason_code="timeout")
SUPPRESSED = JOB.suppress(suppressed_at=LATER, reason_code="hidden")
TERMINATED = JOB.terminate(terminated_at=LATER, reason_code="expired")
BROKER = JOB.record_broker_delivery_acknowledgement(acknowledged_at=LATER)
SCHEDULED = FAILED.schedule_retry(next_attempt_at=DUE, recorded_at=LATER)
DEFERRED = replace(
    JOB, next_attempt_at=DUE, deferral_until=DUE, consecutive_revalidation_deferrals=1
)
RETRY = replace(ACTIVE.attempts[0], attempt_number=2, attempt_id=OTHER, started_at=DUE)
RETRYING = replace(ACTIVE, attempts=(*FAILED.attempts, RETRY), updated_at=DUE)


def rows(job: Job) -> list[dict[str, object]]:
    data = mapping.job_insert_values(job) | {"row_version": 7}
    return [
        data | mapping.attempt_insert_values(job.job_id, attempt)
        for attempt in job.attempts
    ] or [data | {"attempt_id": None}]


def test_parameter_sets_and_metadata() -> None:
    jobs, attempts = tables.delivery_jobs, tables.delivery_attempts
    assert jobs.metadata is attempts.metadata is tables.NOTIFICATION_METADATA
    assert jobs.schema == "notification"
    assert len(jobs.c) == 24 and len(attempts.c) == 11
    data = mapping.job_insert_values(ACK)
    assert data.keys() == set(jobs.c.keys()) - {
        "row_version",
        "locked_by",
        "claim_version",
        "lease_expires_at",
    }
    assert data["category"] == CATEGORY.name
    assert data["source_event_type"] == CATEGORY.value
    assert data["status"] == "ACKNOWLEDGED"
    assert {"destination_id", "telegram_message_id", "telegram_user_id"}.isdisjoint(
        data
    )
    assert mapping.job_update_values(ACK).keys() == {
        "status",
        "broker_delivery_acknowledged_at",
        "terminal_reason_code",
        "suppressed_at",
        "terminated_at",
        "terminal_at",
        "next_attempt_at",
        "consecutive_revalidation_deferrals",
        "deferral_until",
        "updated_at",
    }
    attempt = ACK.attempts[0]
    params = mapping.attempt_insert_values(JOB.job_id, attempt)
    assert params.keys() == set(attempts.c.keys())
    assert params["channel"] == "TELEGRAM"
    assert params["outcome"] == "ACKNOWLEDGED"
    assert mapping.attempt_completion_values(attempt).keys() == {
        "outcome",
        "completed_at",
        "telegram_message_id",
        "outcome_code",
        "retry_after_microseconds",
    }


@pytest.mark.parametrize(
    "job",
    [JOB, ACTIVE, ACK, FAILED, UNKNOWN, SUPPRESSED, TERMINATED, DEFERRED, RETRYING],
)
def test_restore(job: Job) -> None:
    offset = timezone(timedelta(hours=2))
    batch = rows(job)
    for row in batch:
        for key, value in row.items():
            if isinstance(value, datetime):
                row[key] = value.astimezone(offset)
    assert mapping.restore_job(batch) == (7, job)


@pytest.mark.parametrize("terminal", [ACK, SUPPRESSED, TERMINATED])
def test_terminal_freeze(terminal: Job) -> None:
    late = terminal.record_broker_delivery_acknowledgement(acknowledged_at=LATE)
    validate_progression(terminal, late)
    validate_progression(late, late)
    assert mapping.job_update_values(late)["terminal_at"] == LATER
    assert mapping.restore_job(rows(late)) == (7, late)
    with pytest.raises(v.NotificationValidationError):
        mapping.restore_job([rows(late)[0] | {"terminal_at": LATE}])
    with pytest.raises(ConcurrentNotificationUpdateError):
        validate_progression(terminal, replace(terminal, updated_at=LATE))


@pytest.mark.parametrize("micros", [0, 1, LIMIT])
def test_retry_delay_is_exact(micros: int) -> None:
    attempt = replace(FAILED.attempts[0], retry_after=timedelta(microseconds=micros))
    job = replace(FAILED, attempts=(attempt,))
    assert rows(job)[0]["retry_after_microseconds"] == micros
    assert mapping.restore_job(rows(job)) == (7, job)


def test_overflow_is_sanitized() -> None:
    too_large = LIMIT + 1
    attempt = ACTIVE.attempts[0]
    with pytest.raises(v.NotificationValidationError) as error:
        mapping.job_insert_values(
            replace(JOB, intent=replace(INTENT, content_version=2**31))
        )
    assert str(2**31) not in str(error.value)
    with pytest.raises(v.NotificationValidationError) as error:
        mapping.attempt_insert_values(
            JOB.job_id,
            replace(attempt, destination_id=v.TelegramDestinationId(too_large)),
        )
    assert str(too_large) not in str(error.value)
    oversized = ACTIVE.record_telegram_acknowledgement(
        ID, telegram_message_id=v.TelegramMessageId(too_large), acknowledged_at=LATER
    )
    for bad in (
        oversized.attempts[0],
        replace(FAILED.attempts[0], retry_after=timedelta(microseconds=too_large)),
    ):
        with pytest.raises(v.NotificationValidationError) as error:
            mapping.attempt_completion_values(bad)
        assert str(too_large) not in str(error.value)


@pytest.mark.parametrize(
    ("job", "changes"),
    [
        (JOB, {"row_version": 0}),
        (JOB, {"category": "wrong"}),
        (JOB, {"accepted_at": NOW.replace(tzinfo=None)}),
        (JOB, {"updated_at": None}),
        (JOB, {"terminal_at": NOW}),
        (JOB, {"destination_id": 42}),
        (JOB, {"started_at": NOW.replace(tzinfo=None)}),
        (ACK, {"completed_at": LATER.replace(tzinfo=None)}),
        (ACK, {"telegram_message_id": None}),
        (ACK, {"status": "UNKNOWN"}),
        (FAILED, {"attempt_number": 2}),
        (FAILED, {"retry_after_microseconds": -1}),
        (FAILED, {"retry_after_microseconds": 1.5}),
        (FAILED, {"outcome_code": "TELEGRAM_BAD_REQUEST"}),
        (UNKNOWN, {"telegram_message_id": 1}),
        (TERMINATED, {"terminated_at": None}),
    ],
)
def test_invalid_row(job: Job, changes: dict[str, object]) -> None:
    with pytest.raises(v.NotificationValidationError):
        mapping.restore_job([rows(job)[0] | changes])


def test_batch_integrity() -> None:
    first, second = rows(RETRYING)
    for batch in (
        [],
        [first, second | {"job_id": UUID(int=99)}],
        [first, second | {"row_version": 8}],
        rows(JOB) * 2,
    ):
        with pytest.raises(v.NotificationValidationError):
            mapping.restore_job(batch)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (JOB, ACTIVE),
        (ACTIVE, ACK),
        (ACTIVE, UNKNOWN),
        (FAILED, SCHEDULED),
        (SCHEDULED, RETRYING),
        (DEFERRED, JOB.start_attempt(ID, destination_id=DEST, started_at=DUE)),
        (JOB, SUPPRESSED),
        (JOB, TERMINATED),
        (JOB, BROKER),
    ],
)
def test_valid_progression(old: Job, new: Job) -> None:
    validate_progression(old, new)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (JOB, replace(JOB, job_id=v.NotificationJobId(UUID(int=8)))),
        (JOB, replace(JOB, intent=replace(INTENT, content_version=1))),
        (JOB, replace(JOB, accepted_at=NOW - timedelta(seconds=1))),
        (replace(JOB, updated_at=LATER), JOB),
        (BROKER, replace(JOB, updated_at=LATER)),
        (BROKER, replace(BROKER, broker_delivery_acknowledged_at=NOW)),
        (ACTIVE, JOB),
        (ACTIVE, JOB.start_attempt(OTHER, destination_id=DEST, started_at=NOW)),
        (
            ACTIVE,
            JOB.start_attempt(
                ID, destination_id=v.TelegramDestinationId(1), started_at=NOW
            ),
        ),
        (ACTIVE, JOB.start_attempt(ID, destination_id=DEST, started_at=LATER)),
        (FAILED, UNKNOWN),
        (FAILED, replace(JOB, updated_at=LATER)),
        (
            ACK,
            ACTIVE.record_telegram_acknowledgement(
                ID, telegram_message_id=v.TelegramMessageId(1), acknowledged_at=LATER
            ),
        ),
        (SUPPRESSED, TERMINATED),
        (SUPPRESSED, replace(SUPPRESSED, suppressed_at=NOW)),
        (TERMINATED, replace(TERMINATED, terminated_at=NOW)),
        (SUPPRESSED, replace(SUPPRESSED, terminal_reason_code="other")),
        (SCHEDULED, FAILED),
        (SCHEDULED, replace(SCHEDULED, next_attempt_at=DUE - timedelta(seconds=1))),
        (
            SCHEDULED,
            replace(
                RETRYING,
                attempts=(
                    *FAILED.attempts,
                    replace(RETRY, started_at=DUE - timedelta(seconds=1)),
                ),
            ),
        ),
        (DEFERRED, replace(DEFERRED, deferral_until=DUE - timedelta(seconds=1))),
        (DEFERRED, ACTIVE),
        (DEFERRED, JOB),
    ],
)
def test_reject_invalid_progression(old: Job, new: Job) -> None:
    with pytest.raises(ConcurrentNotificationUpdateError):
        validate_progression(old, new)


def test_cumulative_cooldowns_after_late_broker_ack() -> None:
    previous = DEFERRED.record_broker_delivery_acknowledgement(acknowledged_at=LATE)
    recorded = LATE + timedelta(minutes=42)
    due = recorded + timedelta(hours=1)
    updated = replace(
        previous,
        consecutive_revalidation_deferrals=5,
        updated_at=recorded,
        deferral_until=due,
        next_attempt_at=due,
    )
    validate_progression(previous, updated)
    early = recorded - timedelta(microseconds=1)
    premature = replace(updated, updated_at=early)
    for invalid in (
        premature,
        premature.terminate(terminated_at=early, reason_code="expired"),
        replace(updated, deferral_until=due - timedelta(microseconds=1)),
    ):
        with pytest.raises(ConcurrentNotificationUpdateError):
            validate_progression(previous, invalid)


@pytest.mark.parametrize("previous", [ACTIVE, FAILED])
def test_unscheduled_retry_floor(previous: Job) -> None:
    due = LATER + timedelta(minutes=2)
    deferred = replace(
        FAILED,
        consecutive_revalidation_deferrals=1,
        updated_at=LATER + timedelta(seconds=30),
        deferral_until=due,
        next_attempt_at=due,
    )
    validate_progression(previous, deferred)
    with pytest.raises(ConcurrentNotificationUpdateError):
        validate_progression(previous, replace(deferred, updated_at=LATER))


def test_initial_and_merged_deferral_bounds() -> None:
    validate_progression(JOB, DEFERRED)
    early = replace(DEFERRED, updated_at=LATER)
    validate_progression(BROKER, replace(early, broker_delivery_acknowledged_at=LATER))
    validate_progression(
        JOB, DEFERRED.terminate(terminated_at=DUE, reason_code="DELIVERY_EXPIRED")
    )


def test_unschedulable_provider_delay_fails_closed() -> None:
    limited = replace(
        FAILED,
        attempts=(
            replace(FAILED.attempts[0], retry_after=timedelta(microseconds=LIMIT)),
        ),
    )
    expired = replace(
        limited.terminate(terminated_at=DUE, reason_code="DELIVERY_EXPIRED"),
        consecutive_revalidation_deferrals=1,
    )
    with pytest.raises(ConcurrentNotificationUpdateError):
        validate_progression(limited, expired)
