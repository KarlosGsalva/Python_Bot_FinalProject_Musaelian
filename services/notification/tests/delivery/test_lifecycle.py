from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest

from notification.delivery.domain.lifecycle import NotificationDeliveryJob
from notification.delivery.domain.values import (
    DeliveryAttemptId,
    DeliveryChannel,
    DeliveryOutcome,
    LogicalNotificationIntent,
    NotificationCategory,
    NotificationJobId,
    NotificationStateError,
    NotificationValidationError,
    RecipientUserId,
    SourceEventId,
    TargetEntityId,
    TelegramDestinationId,
    TelegramMessageId,
)

ACCEPTED = datetime(2026, 12, 20, tzinfo=UTC)
STARTED = ACCEPTED + timedelta(seconds=1)
COMPLETED = STARTED + timedelta(seconds=1)
LATER = COMPLETED + timedelta(seconds=1)


@pytest.fixture
def job() -> NotificationDeliveryJob:
    intent = LogicalNotificationIntent(
        SourceEventId(UUID(int=1)),
        "listing.moderation.approved.v1",
        NotificationCategory.LISTING_MODERATION_APPROVED,
        RecipientUserId(UUID(int=2)),
        TargetEntityId(UUID(int=3)),
        1,
        LATER,
    )
    return NotificationDeliveryJob(NotificationJobId(UUID(int=4)), intent, ACCEPTED)


def test_job_starts_pending_despite_source_clock_skew(
    job: NotificationDeliveryJob,
) -> None:
    assert job.accepted_at < job.intent.occurred_at
    assert job.status is DeliveryOutcome.PENDING
    assert job.updated_at == job.accepted_at
    assert job.attempts == ()
    assert job.terminal_reason_code is None
    assert not job.has_broker_delivery_acknowledgement


def test_broker_ack_is_a_separate_idempotent_fact(job: NotificationDeliveryJob) -> None:
    recorded = job.record_broker_delivery_acknowledgement(acknowledged_at=STARTED)
    assert recorded.has_broker_delivery_acknowledgement
    assert not job.has_broker_delivery_acknowledgement
    assert recorded.broker_delivery_acknowledged_at == STARTED
    assert recorded.updated_at == STARTED
    assert recorded.status is DeliveryOutcome.PENDING
    assert recorded.attempts == ()
    assert recorded.acceptance_evidence is None
    assert recorded.terminal_reason_code is None
    assert not recorded.is_telegram_acknowledged
    zero_offset = timezone(timedelta(0), "zero")
    repeated = recorded.record_broker_delivery_acknowledgement(
        acknowledged_at=STARTED.astimezone(zero_offset),
    )
    assert repeated is recorded
    with pytest.raises(NotificationStateError):
        recorded.record_broker_delivery_acknowledgement(acknowledged_at=COMPLETED)


def test_broker_ack_preserves_newer_lifecycle_timestamp(
    job: NotificationDeliveryJob,
) -> None:
    newer = replace(job, updated_at=LATER)
    recorded = newer.record_broker_delivery_acknowledgement(acknowledged_at=ACCEPTED)
    assert recorded.broker_delivery_acknowledged_at == ACCEPTED
    assert recorded.updated_at == LATER


def test_broker_ack_cannot_precede_acceptance(job: NotificationDeliveryJob) -> None:
    with pytest.raises(NotificationValidationError):
        job.record_broker_delivery_acknowledgement(
            acknowledged_at=ACCEPTED - timedelta(seconds=1)
        )


ATTEMPT_ID = DeliveryAttemptId(UUID(int=5))
OTHER_ID = DeliveryAttemptId(UUID(int=6))
DESTINATION = TelegramDestinationId(450371)
MESSAGE = TelegramMessageId(152)


@pytest.fixture
def active(job: NotificationDeliveryJob) -> NotificationDeliveryJob:
    return job.start_attempt(ATTEMPT_ID, destination_id=DESTINATION, started_at=STARTED)


@pytest.fixture
def acknowledged(active: NotificationDeliveryJob) -> NotificationDeliveryJob:
    return active.record_telegram_acknowledgement(
        ATTEMPT_ID,
        telegram_message_id=MESSAGE,
        acknowledged_at=COMPLETED,
    )


def test_telegram_acceptance_is_terminal_without_read_evidence(
    job: NotificationDeliveryJob,
    active: NotificationDeliveryJob,
    acknowledged: NotificationDeliveryJob,
) -> None:
    assert job.allows_initial_attempt
    assert active.status is DeliveryOutcome.IN_PROGRESS
    assert active.attempts[0].attempt_number == 1
    assert active.attempts[0].started_at == STARTED
    assert active.attempts[0].outcome is DeliveryOutcome.IN_PROGRESS
    assert active.acceptance_evidence is None
    assert acknowledged.status is DeliveryOutcome.ACKNOWLEDGED
    assert acknowledged.updated_at == COMPLETED
    assert acknowledged.is_terminal and acknowledged.is_telegram_acknowledged
    assert not acknowledged.allows_initial_attempt
    assert not acknowledged.can_retry_for_unknown_read_state
    evidence = acknowledged.acceptance_evidence
    assert evidence is not None
    assert evidence is acknowledged.attempts[0].acceptance_evidence
    assert evidence.telegram_message_id == MESSAGE
    assert evidence.attempt_id == ATTEMPT_ID
    assert evidence.acknowledged_at == COMPLETED
    assert evidence.channel is DeliveryChannel.TELEGRAM
    assert evidence.destination_id == DESTINATION
    assert evidence.proves_api_acceptance
    assert not evidence.proves_user_read
    assert not evidence.read_state_known
    assert acknowledged.attempts[0].completed_at == COMPLETED
    assert "450371" not in repr(acknowledged)


def test_late_broker_fact_preserves_telegram_evidence(
    acknowledged: NotificationDeliveryJob,
) -> None:
    recorded = acknowledged.record_broker_delivery_acknowledgement(
        acknowledged_at=LATER
    )
    assert recorded.updated_at == LATER
    assert recorded.attempts is acknowledged.attempts
    assert recorded.status is acknowledged.status
    assert recorded.acceptance_evidence is acknowledged.acceptance_evidence
    assert recorded.terminal_reason_code is acknowledged.terminal_reason_code


def test_completion_after_later_broker_fact_keeps_update_time(
    active: NotificationDeliveryJob,
) -> None:
    broker_ack = active.record_broker_delivery_acknowledgement(acknowledged_at=LATER)
    completed = broker_ack.record_telegram_acknowledgement(
        ATTEMPT_ID,
        telegram_message_id=MESSAGE,
        acknowledged_at=COMPLETED,
    )
    assert completed.updated_at == LATER
    assert completed.attempts[0].completed_at == COMPLETED


def test_attempt_start_requires_current_pending_job(
    job: NotificationDeliveryJob,
    active: NotificationDeliveryJob,
    acknowledged: NotificationDeliveryJob,
) -> None:
    for state in (active, acknowledged):
        with pytest.raises(NotificationStateError):
            state.start_attempt(OTHER_ID, destination_id=DESTINATION, started_at=LATER)
    with pytest.raises(NotificationValidationError):
        job.record_broker_delivery_acknowledgement(acknowledged_at=LATER).start_attempt(
            ATTEMPT_ID,
            destination_id=DESTINATION,
            started_at=STARTED,
        )


def test_telegram_completion_requires_matching_active_attempt(
    job: NotificationDeliveryJob,
    active: NotificationDeliveryJob,
    acknowledged: NotificationDeliveryJob,
) -> None:
    for state, attempt_id in (
        (job, ATTEMPT_ID),
        (active, OTHER_ID),
        (acknowledged, ATTEMPT_ID),
    ):
        with pytest.raises(NotificationStateError):
            state.record_telegram_acknowledgement(
                attempt_id,
                telegram_message_id=MESSAGE,
                acknowledged_at=LATER,
            )
    with pytest.raises(NotificationValidationError):
        active.record_telegram_acknowledgement(
            ATTEMPT_ID,
            telegram_message_id=MESSAGE,
            acknowledged_at=ACCEPTED,
        )


def conclude(
    job: NotificationDeliveryJob,
    outcome: DeliveryOutcome,
    attempt_id: DeliveryAttemptId = ATTEMPT_ID,
) -> NotificationDeliveryJob:
    if outcome is DeliveryOutcome.RECOVERABLE_FAILURE:
        return job.record_recoverable_failure(
            attempt_id, failed_at=COMPLETED, error_code="busy"
        )
    if outcome is DeliveryOutcome.UNKNOWN:
        return job.record_unknown_outcome(
            attempt_id, recorded_at=COMPLETED, reason_code="timeout"
        )
    return job.record_terminal_failure(
        attempt_id, failed_at=COMPLETED, error_code="blocked"
    )


@pytest.mark.parametrize(
    ("outcome", "code", "terminal", "ambiguous"),
    [
        (DeliveryOutcome.RECOVERABLE_FAILURE, "busy", False, False),
        (DeliveryOutcome.UNKNOWN, "timeout", False, True),
        (DeliveryOutcome.TERMINAL_FAILURE, "blocked", True, False),
    ],
)
def test_nonacceptance_outcomes(
    active: NotificationDeliveryJob,
    outcome: DeliveryOutcome,
    code: str,
    terminal: bool,
    ambiguous: bool,
) -> None:
    result = conclude(active, outcome)
    assert result.status is outcome
    assert result.attempts[0].outcome is outcome
    assert result.attempts[0].outcome_code == code
    assert result.attempts[0].completed_at == COMPLETED
    assert result.updated_at == COMPLETED
    assert result.terminal_reason_code == (code if terminal else None)
    assert not result.is_telegram_acknowledged
    assert result.acceptance_evidence is None
    assert result.is_terminal is terminal
    assert result.is_outcome_unknown is ambiguous
    assert result.has_ambiguous_attempt is ambiguous
    assert result.is_definite_failure is not ambiguous
    assert result.requires_retry_policy_decision is not terminal
    with pytest.raises(NotificationStateError):
        result.start_attempt(OTHER_ID, destination_id=DESTINATION, started_at=LATER)


@pytest.mark.parametrize(
    "outcome",
    [
        DeliveryOutcome.RECOVERABLE_FAILURE,
        DeliveryOutcome.UNKNOWN,
        DeliveryOutcome.TERMINAL_FAILURE,
    ],
)
def test_nonacceptance_requires_matching_active_attempt(
    active: NotificationDeliveryJob,
    acknowledged: NotificationDeliveryJob,
    outcome: DeliveryOutcome,
) -> None:
    evidence = acknowledged.acceptance_evidence
    assert evidence is not None
    assert not acknowledged.is_outcome_unknown
    assert not acknowledged.has_ambiguous_attempt
    with pytest.raises(NotificationStateError):
        conclude(acknowledged, outcome)
    assert acknowledged.acceptance_evidence is evidence
    with pytest.raises(NotificationStateError):
        conclude(active, outcome, OTHER_ID)


@pytest.mark.parametrize(
    "original_status",
    [
        DeliveryOutcome.PENDING,
        DeliveryOutcome.RECOVERABLE_FAILURE,
        DeliveryOutcome.UNKNOWN,
    ],
)
def test_job_level_suppression_preserves_attempt_history(
    job: NotificationDeliveryJob,
    active: NotificationDeliveryJob,
    original_status: DeliveryOutcome,
) -> None:
    original = (
        job
        if original_status is DeliveryOutcome.PENDING
        else conclude(active, original_status)
    )
    suppressed = original.suppress(
        suppressed_at=LATER, reason_code="no_longer_eligible"
    )
    assert suppressed.status is DeliveryOutcome.SUPPRESSED
    assert suppressed.terminal_reason_code == "no_longer_eligible"
    assert suppressed.updated_at == LATER
    assert suppressed.attempts is original.attempts
    assert suppressed.is_terminal
    assert not suppressed.requires_retry_policy_decision
    assert not suppressed.is_outcome_unknown
    assert not suppressed.is_definite_failure
    assert suppressed.has_ambiguous_attempt is (
        original_status is DeliveryOutcome.UNKNOWN
    )
    assert replace(suppressed) == suppressed
    with pytest.raises(NotificationStateError):
        suppressed.start_attempt(OTHER_ID, destination_id=DESTINATION, started_at=LATER)


def test_suppression_rejects_dispatch_and_terminal_states(
    job: NotificationDeliveryJob,
    active: NotificationDeliveryJob,
    acknowledged: NotificationDeliveryJob,
) -> None:
    for state in (
        active,
        acknowledged,
        conclude(active, DeliveryOutcome.TERMINAL_FAILURE),
        job.suppress(suppressed_at=LATER, reason_code="ineligible"),
    ):
        with pytest.raises(NotificationStateError):
            state.suppress(suppressed_at=LATER, reason_code="ineligible")
    assert acknowledged.acceptance_evidence is not None


def test_suppression_rejects_old_timestamp_and_unsafe_reason(
    job: NotificationDeliveryJob,
) -> None:
    with pytest.raises(NotificationValidationError):
        job.suppress(suppressed_at=STARTED, reason_code="private reason")
    updated = job.record_broker_delivery_acknowledgement(acknowledged_at=LATER)
    with pytest.raises(NotificationValidationError):
        updated.suppress(suppressed_at=STARTED, reason_code="ineligible")


def test_reconstruction_rejects_invalid_job_state(
    job: NotificationDeliveryJob,
    active: NotificationDeliveryJob,
    acknowledged: NotificationDeliveryJob,
) -> None:
    evidence = acknowledged.acceptance_evidence
    assert evidence is not None
    terminal = conclude(active, DeliveryOutcome.TERMINAL_FAILURE)
    for original, fields in (
        (job, {"attempts": []}),
        (job, {"job_id": ATTEMPT_ID}),
        (job, {"intent": "private payload"}),
        (job, {"status": "pending"}),
        (job, {"status": DeliveryOutcome.IN_PROGRESS}),
        (job, {"attempts": (object(),)}),
        (job, {"broker_delivery_acknowledged_at": ACCEPTED - timedelta(seconds=1)}),
        (job, {"updated_at": ACCEPTED - timedelta(seconds=1)}),
        (job, {"broker_delivery_acknowledged_at": LATER, "updated_at": STARTED}),
        (job, {"acceptance_evidence": evidence}),
        (job, {"terminal_reason_code": "unexpected"}),
        (active, {"status": DeliveryOutcome.PENDING}),
        (
            active,
            {
                "status": DeliveryOutcome.SUPPRESSED,
                "terminal_reason_code": "ineligible",
            },
        ),
        (active, {"updated_at": ACCEPTED}),
        (active, {"accepted_at": LATER, "updated_at": LATER}),
        (
            acknowledged,
            {
                "status": DeliveryOutcome.SUPPRESSED,
                "terminal_reason_code": "ineligible",
            },
        ),
        (acknowledged, {"updated_at": STARTED}),
        (acknowledged, {"acceptance_evidence": None}),
        (
            acknowledged,
            {
                "acceptance_evidence": replace(
                    evidence, telegram_message_id=TelegramMessageId(999)
                )
            },
        ),
        (acknowledged, {"terminal_reason_code": "unexpected"}),
        (terminal, {"terminal_reason_code": None}),
        (terminal, {"terminal_reason_code": "different"}),
        (terminal, {"status": DeliveryOutcome.SUPPRESSED}),
        (
            replace(
                job,
                status=DeliveryOutcome.SUPPRESSED,
                suppressed_at=ACCEPTED,
                terminal_reason_code="ineligible",
            ),
            {"terminal_reason_code": None},
        ),
        (
            replace(
                job,
                status=DeliveryOutcome.SUPPRESSED,
                suppressed_at=ACCEPTED,
                terminal_reason_code="ineligible",
            ),
            {"terminal_reason_code": "private reason"},
        ),
    ):
        with pytest.raises(NotificationValidationError) as error:
            replace(original, **fields)
        assert "private" not in str(error.value)


def test_reconstruction_validates_order_and_identity(
    active: NotificationDeliveryJob,
    acknowledged: NotificationDeliveryJob,
) -> None:
    ambiguous = conclude(active, DeliveryOutcome.UNKNOWN)
    terminal = conclude(active, DeliveryOutcome.TERMINAL_FAILURE)
    first = ambiguous.attempts[0]
    next_attempt = replace(
        active.attempts[0],
        attempt_number=2,
        attempt_id=OTHER_ID,
        started_at=COMPLETED + timedelta(seconds=30),
    )
    rehydrated = replace(
        active, attempts=(first, next_attempt), updated_at=next_attempt.started_at
    )
    assert rehydrated.has_ambiguous_attempt
    outcome = rehydrated.record_telegram_acknowledgement(
        OTHER_ID,
        telegram_message_id=MESSAGE,
        acknowledged_at=LATER + timedelta(seconds=30),
    )
    assert outcome.attempts[0] is first
    assert outcome.has_ambiguous_attempt
    assert outcome.is_telegram_acknowledged
    assert not outcome.is_definite_failure
    for attempts in (
        (next_attempt,),
        (first, replace(next_attempt, attempt_number=3)),
        (first, replace(next_attempt, attempt_id=ATTEMPT_ID)),
        (first, replace(next_attempt, started_at=STARTED)),
        (active.attempts[0], next_attempt),
        (terminal.attempts[0], next_attempt),
        (acknowledged.attempts[0], next_attempt),
    ):
        with pytest.raises(NotificationValidationError):
            replace(active, attempts=attempts, updated_at=LATER + timedelta(seconds=30))
    evidence = acknowledged.acceptance_evidence
    assert evidence is not None
    duplicate = replace(
        acknowledged.attempts[0],
        attempt_number=2,
        attempt_id=OTHER_ID,
        started_at=COMPLETED,
        acceptance_evidence=replace(evidence, attempt_id=OTHER_ID),
    )
    with pytest.raises(NotificationValidationError):
        replace(
            acknowledged,
            attempts=(*acknowledged.attempts, duplicate),
            acceptance_evidence=duplicate.acceptance_evidence,
        )


def test_conflicting_broker_replay_raises_state_error(
    job: NotificationDeliveryJob,
) -> None:
    recorded = job.record_broker_delivery_acknowledgement(acknowledged_at=STARTED)
    with pytest.raises(NotificationStateError):
        recorded.record_broker_delivery_acknowledgement(
            acknowledged_at=ACCEPTED - timedelta(seconds=1),
        )


def test_late_ack_preserves_distinct_suppression_times(
    job: NotificationDeliveryJob,
) -> None:
    earlier = job.suppress(suppressed_at=LATER, reason_code="stale")
    fifth = ACCEPTED + timedelta(seconds=5)
    later = job.suppress(suppressed_at=fifth, reason_code="stale")
    seventh = ACCEPTED + timedelta(seconds=7)
    first = earlier.record_broker_delivery_acknowledgement(acknowledged_at=seventh)
    second = later.record_broker_delivery_acknowledgement(acknowledged_at=seventh)
    assert first.updated_at == second.updated_at == seventh
    assert first != second
    assert first.suppressed_at == LATER
    assert second.suppressed_at == fifth


def test_reconstruction_requires_suppression_time(job: NotificationDeliveryJob) -> None:
    with pytest.raises(NotificationValidationError):
        replace(job, status=DeliveryOutcome.SUPPRESSED, terminal_reason_code="stale")


def test_suppression_timestamp_boundaries(
    job: NotificationDeliveryJob,
    active: NotificationDeliveryJob,
    acknowledged: NotificationDeliveryJob,
) -> None:
    unknown = conclude(active, DeliveryOutcome.UNKNOWN)
    for state in (
        job,
        active,
        acknowledged,
        unknown,
        conclude(active, DeliveryOutcome.RECOVERABLE_FAILURE),
        conclude(active, DeliveryOutcome.TERMINAL_FAILURE),
    ):
        with pytest.raises(NotificationValidationError):
            replace(state, suppressed_at=ACCEPTED)
    suppressed = job.suppress(suppressed_at=LATER, reason_code="stale")
    for invalid in (
        ACCEPTED - timedelta(seconds=1),
        LATER.replace(tzinfo=None),
        LATER.astimezone(timezone(timedelta(hours=2))),
    ):
        with pytest.raises(NotificationValidationError):
            replace(suppressed, suppressed_at=invalid)
    with pytest.raises(NotificationValidationError):
        replace(suppressed, updated_at=COMPLETED)
    after_attempt = unknown.suppress(suppressed_at=COMPLETED, reason_code="stale")
    with pytest.raises(NotificationValidationError):
        replace(after_attempt, suppressed_at=STARTED)
    zero = timezone(timedelta(0), "zero")
    normalized = replace(after_attempt, suppressed_at=COMPLETED.astimezone(zero))
    assert normalized.suppressed_at is not None
    assert normalized.suppressed_at.tzinfo is UTC


@pytest.mark.parametrize(
    "failure", [DeliveryOutcome.RECOVERABLE_FAILURE, DeliveryOutcome.TERMINAL_FAILURE]
)
def test_failure_after_unknown_remains_ambiguous(
    active: NotificationDeliveryJob, failure: DeliveryOutcome
) -> None:
    first = conclude(active, DeliveryOutcome.UNKNOWN).attempts[0]
    clean = conclude(active, failure)
    assert clean.is_definite_failure
    second = replace(
        clean.attempts[0],
        attempt_id=OTHER_ID,
        attempt_number=2,
        started_at=COMPLETED + timedelta(seconds=30),
        completed_at=LATER + timedelta(seconds=30),
    )
    restored = replace(
        clean,
        attempts=(first, second),
        updated_at=LATER + timedelta(seconds=30),
        terminated_at=LATER + timedelta(seconds=30)
        if failure is DeliveryOutcome.TERMINAL_FAILURE
        else None,
    )
    assert restored.has_ambiguous_attempt
    assert not restored.is_definite_failure
