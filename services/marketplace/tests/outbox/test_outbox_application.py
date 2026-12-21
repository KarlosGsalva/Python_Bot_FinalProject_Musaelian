"""Validation and contract invariants for the outbox publisher port."""

from dataclasses import FrozenInstanceError

import pytest

from marketplace.outbox.application import (
    OutboxPublisher,
    PublishOutcomeStatus,
    PublishResult,
)
from marketplace.outbox.domain import OutboxValidationError


def test_publish_result_constructors_and_immutability() -> None:
    accepted = PublishResult.accepted()
    assert accepted.status is PublishOutcomeStatus.ACCEPTED
    assert accepted.status.value == "ACCEPTED"
    assert accepted.error_code is None
    assert not hasattr(accepted, "__dict__")
    with pytest.raises(FrozenInstanceError):
        accepted.error_code = "X"  # ty: ignore[invalid-assignment]

    unroutable = PublishResult.unroutable()
    assert unroutable.status is PublishOutcomeStatus.UNROUTABLE
    assert unroutable.status.value == "UNROUTABLE"
    assert unroutable.error_code == "BROKER_UNROUTABLE"

    unknown = PublishResult.unknown("BROKER_CONFIRM_TIMEOUT")
    assert unknown.status is PublishOutcomeStatus.UNKNOWN
    assert unknown.status.value == "UNKNOWN"
    assert unknown.error_code == "BROKER_CONFIRM_TIMEOUT"
    assert hasattr(OutboxPublisher, "publish")


@pytest.mark.parametrize(
    ("status", "error_code"),
    [
        ("ACCEPTED", None),
        (PublishOutcomeStatus.ACCEPTED, "BROKER_UNAVAILABLE"),
        (PublishOutcomeStatus.UNROUTABLE, None),
        (PublishOutcomeStatus.UNROUTABLE, "BROKER_UNAVAILABLE"),
        (PublishOutcomeStatus.UNKNOWN, None),
        (PublishOutcomeStatus.UNKNOWN, ""),
        (PublishOutcomeStatus.UNKNOWN, "lowercase"),
        (PublishOutcomeStatus.UNKNOWN, "1INVALID"),
        (PublishOutcomeStatus.UNKNOWN, "HAS SPACE"),
        (PublishOutcomeStatus.UNKNOWN, "A" * 65),
        (PublishOutcomeStatus.UNKNOWN, 123),
    ],
)
def test_publish_result_rejects_invalid_combinations(
    status: object, error_code: object
) -> None:
    with pytest.raises(OutboxValidationError):
        PublishResult(status, error_code)  # ty: ignore[invalid-argument-type]
