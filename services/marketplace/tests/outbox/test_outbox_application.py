"""Validation and contract invariants for the outbox publisher port."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone

import pytest

from marketplace.outbox.application import (
    OutboxPublisher,
    OutboxRelayBatchResult,
    OutboxRelayPolicy,
    OutboxRelayUnitOfWork,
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


def test_outbox_relay_policy_defaults_and_capped_backoff() -> None:
    policy = OutboxRelayPolicy()
    assert policy.lease_seconds == 30
    assert policy.batch_size == 20
    assert policy.backoff_seconds == (5, 15, 60, 300, 900)
    assert not hasattr(policy, "__dict__")
    assert hasattr(OutboxRelayUnitOfWork, "commit")

    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    expected = [5, 15, 60, 300, 900, 900, 900]
    for attempt, delay in enumerate(expected, start=1):
        assert policy.next_attempt_at(now=now, publish_attempts=attempt) == (
            now + timedelta(seconds=delay)
        )


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"lease_seconds": 0}, "lease_seconds"),
        ({"lease_seconds": 3601}, "lease_seconds"),
        ({"lease_seconds": True}, "lease_seconds"),
        ({"batch_size": 0}, "batch_size"),
        ({"batch_size": 101}, "batch_size"),
        ({"batch_size": False}, "batch_size"),
        ({"backoff_seconds": ()}, "backoff_seconds"),
        ({"backoff_seconds": [5, 15]}, "backoff_seconds"),
        ({"backoff_seconds": (0,)}, "backoff_seconds"),
        ({"backoff_seconds": (86401,)}, "backoff_seconds"),
        ({"backoff_seconds": (True,)}, "backoff_seconds"),
        ({"backoff_seconds": (15, 5)}, "backoff_seconds"),
    ],
)
def test_outbox_relay_policy_rejects_invalid_bounds(
    kwargs: dict[str, object], match: str
) -> None:
    with pytest.raises(OutboxValidationError, match=match):
        OutboxRelayPolicy(**kwargs)  # ty: ignore[invalid-argument-type]


def test_outbox_relay_policy_rejects_bad_backoff_inputs() -> None:
    policy = OutboxRelayPolicy()
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    non_utc = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    with pytest.raises(OutboxValidationError):
        policy.next_attempt_at(now=non_utc, publish_attempts=1)
    with pytest.raises(OutboxValidationError):
        policy.next_attempt_at(now=now, publish_attempts=0)
    with pytest.raises(OutboxValidationError):
        policy.next_attempt_at(now=now, publish_attempts=True)


def test_outbox_relay_batch_result_valid_and_invalid() -> None:
    empty = OutboxRelayBatchResult()
    assert (
        empty.claimed,
        empty.published,
        empty.unroutable,
        empty.unknown,
        empty.stale_fenced,
    ) == (0, 0, 0, 0, 0)
    batch = OutboxRelayBatchResult(
        claimed=4, published=1, unroutable=1, unknown=1, stale_fenced=1
    )
    assert batch.claimed == 4
    with pytest.raises(OutboxValidationError):
        OutboxRelayBatchResult(claimed=2, published=1)
    with pytest.raises(OutboxValidationError):
        OutboxRelayBatchResult(claimed=-1)
    with pytest.raises(OutboxValidationError):
        OutboxRelayBatchResult(claimed=True, published=True)
