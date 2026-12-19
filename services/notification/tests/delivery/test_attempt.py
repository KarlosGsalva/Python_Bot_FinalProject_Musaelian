from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from typing import cast
from uuid import UUID

import pytest

from notification.delivery.domain.attempt import (
    DeliveryAttemptRecord,
    TelegramAcceptanceEvidence,
)
from notification.delivery.domain.values import (
    DeliveryAttemptId,
    DeliveryChannel,
    DeliveryOutcome,
    NotificationValidationError,
    TelegramDestinationId,
    TelegramMessageId,
)

START = datetime(2026, 12, 20, tzinfo=UTC)
END = START + timedelta(seconds=1)
ATTEMPT_ID = DeliveryAttemptId(UUID(int=5))
DESTINATION = TelegramDestinationId(231789)
CHANNEL = DeliveryChannel.TELEGRAM


@pytest.fixture
def evidence() -> TelegramAcceptanceEvidence:
    zone = timezone(timedelta(0), "zero")
    return TelegramAcceptanceEvidence(
        ATTEMPT_ID,
        DESTINATION,
        TelegramMessageId(152),
        END.astimezone(zone),
    )


@pytest.fixture
def active() -> DeliveryAttemptRecord:
    return DeliveryAttemptRecord(
        ATTEMPT_ID,
        1,
        CHANNEL,
        DESTINATION,
        START,
        DeliveryOutcome.IN_PROGRESS,
    )


def test_evidence_is_immutable_and_normalized(
    evidence: TelegramAcceptanceEvidence,
) -> None:
    assert evidence.acknowledged_at.tzinfo is UTC
    assert "231789" not in repr(evidence)
    with pytest.raises(FrozenInstanceError):
        cast(object, evidence).__setattr__("acknowledged_at", START)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("attempt_id", UUID(int=5)),
        ("destination_id", TelegramMessageId(1)),
        ("telegram_message_id", 1),
        ("channel", "telegram"),
        ("acknowledged_at", END.replace(tzinfo=None)),
    ],
)
def test_invalid_evidence(
    evidence: TelegramAcceptanceEvidence, field: str, value: object
) -> None:
    with pytest.raises(NotificationValidationError):
        replace(evidence, **{field: value})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("attempt_id", UUID(int=5)),
        ("attempt_number", True),
        ("attempt_number", 0),
        ("destination_id", TelegramMessageId(1)),
        ("channel", "telegram"),
        ("outcome", "in_progress"),
        ("outcome", DeliveryOutcome.PENDING),
        ("outcome", DeliveryOutcome.SUPPRESSED),
        ("completed_at", END),
        ("outcome_code", "busy"),
        ("acceptance_evidence", object()),
        ("started_at", START.replace(tzinfo=None)),
    ],
)
def test_invalid_active_attempt(
    active: DeliveryAttemptRecord, field: str, value: object
) -> None:
    with pytest.raises(NotificationValidationError):
        replace(active, **{field: value})


def test_accepted_attempt_needs_exact_evidence(
    active: DeliveryAttemptRecord,
    evidence: TelegramAcceptanceEvidence,
) -> None:
    completed = replace(
        active,
        outcome=DeliveryOutcome.ACKNOWLEDGED,
        completed_at=END,
        acceptance_evidence=evidence,
    )
    for fields in (
        {"completed_at": None},
        {"completed_at": START - timedelta(seconds=1)},
        {"acceptance_evidence": None},
        {"acceptance_evidence": object()},
        {
            "acceptance_evidence": replace(
                evidence, destination_id=TelegramDestinationId(8)
            )
        },
        {
            "acceptance_evidence": replace(
                evidence, attempt_id=DeliveryAttemptId(UUID(int=6))
            )
        },
        {"acceptance_evidence": replace(evidence, acknowledged_at=START)},
        {"outcome_code": "unexpected"},
    ):
        with pytest.raises(NotificationValidationError):
            replace(completed, **fields)


def test_failed_attempt_needs_code_and_no_acceptance(
    active: DeliveryAttemptRecord,
    evidence: TelegramAcceptanceEvidence,
) -> None:
    failed = replace(
        active,
        outcome=DeliveryOutcome.RECOVERABLE_FAILURE,
        completed_at=END,
        outcome_code="busy",
    )
    for fields in (
        {"outcome_code": None},
        {"outcome_code": "private provider failure"},
        {"acceptance_evidence": evidence},
    ):
        with pytest.raises(NotificationValidationError) as error:
            replace(failed, **fields)
        assert "private provider failure" not in str(error.value)
