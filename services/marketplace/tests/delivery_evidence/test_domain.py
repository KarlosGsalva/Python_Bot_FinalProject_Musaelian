"""Contract checks for received delivery evidence."""

from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import cast
from uuid import UUID

import pytest

from marketplace.delivery_evidence.domain import (
    AttemptId,
    DeliveryEvidenceValidationError,
    DeliveryJobId,
    OutcomeEventId,
    OutcomeStatus,
    ReturnedDeliveryEvidence,
    SourceEventId,
)

_RECORDED_AT = datetime(2026, 12, 31, 16, tzinfo=UTC)
_ID = UUID(int=1)


def _evidence() -> ReturnedDeliveryEvidence:
    return ReturnedDeliveryEvidence(
        OutcomeEventId(_ID),
        SourceEventId(UUID(int=2)),
        DeliveryJobId(UUID(int=3)),
        AttemptId(UUID(int=4)),
        "synthetic.evidence.v1",
        OutcomeStatus.UNKNOWN,
        _RECORDED_AT,
        None,
    )


def test_e2_payload_contains_exactly_the_eight_approved_fields() -> None:
    assert {field.name for field in fields(ReturnedDeliveryEvidence)} == {
        "outcome_event_id",
        "source_event_id",
        "delivery_job_id",
        "attempt_id",
        "category",
        "outcome_status",
        "recorded_at",
        "correlation_id",
    }


@pytest.mark.parametrize(
    "identity_type", [OutcomeEventId, SourceEventId, DeliveryJobId, AttemptId]
)
@pytest.mark.parametrize(
    "invalid",
    [
        "00000000-0000-0000-0000-000000000001",
        1,
        None,
        pytest.param(UUID.__new__(UUID), id="uninitialized-uuid"),
    ],
)
def test_identity_rejects_malformed_uuid(identity_type: type, invalid: object) -> None:
    with pytest.raises(DeliveryEvidenceValidationError):
        identity_type(invalid)


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("outcome_event_id", SourceEventId(_ID)),
        ("source_event_id", DeliveryJobId(_ID)),
        ("delivery_job_id", AttemptId(_ID)),
        ("attempt_id", OutcomeEventId(_ID)),
        ("outcome_event_id", _ID),
        ("source_event_id", _ID),
        ("delivery_job_id", _ID),
        ("attempt_id", _ID),
        ("attempt_id", None),
    ],
)
def test_evidence_rejects_wrong_identity_role(field: str, invalid: object) -> None:
    with pytest.raises(DeliveryEvidenceValidationError):
        replace(_evidence(), **{field: invalid})


@pytest.mark.parametrize("invalid", [None, "", 1])
def test_evidence_rejects_invalid_category(invalid: object) -> None:
    with pytest.raises(DeliveryEvidenceValidationError):
        replace(_evidence(), category=cast(str, invalid))


@pytest.mark.parametrize(
    "invalid",
    [
        "pending",
        "in_progress",
        "suppressed",
        "acknowledged",
        "unknown",
        None,
        1,
    ],
)
def test_evidence_rejects_non_completed_or_untyped_status(invalid: object) -> None:
    with pytest.raises(DeliveryEvidenceValidationError):
        replace(_evidence(), outcome_status=cast(OutcomeStatus, invalid))


@pytest.mark.parametrize(
    "invalid",
    [
        _RECORDED_AT.replace(tzinfo=None),
        _RECORDED_AT.astimezone(timezone(timedelta(hours=2))),
        "2026-12-31T16:00:00Z",
        None,
    ],
)
def test_evidence_rejects_non_utc_timestamp(invalid: object) -> None:
    with pytest.raises(DeliveryEvidenceValidationError):
        replace(_evidence(), recorded_at=cast(datetime, invalid))


@pytest.mark.parametrize("invalid", ["", "a" * 65, "a b", "a/b", "a\n", "é", 7])
def test_evidence_rejects_invalid_correlation_id(invalid: object) -> None:
    with pytest.raises(DeliveryEvidenceValidationError):
        replace(_evidence(), correlation_id=cast(str | None, invalid))


@pytest.mark.parametrize(
    "status",
    [
        OutcomeStatus.ACKNOWLEDGED,
        OutcomeStatus.RECOVERABLE_FAILURE,
        OutcomeStatus.UNKNOWN,
        OutcomeStatus.TERMINAL_FAILURE,
    ],
)
@pytest.mark.parametrize("correlation", [None, "A-z._09", "a" * 64])
def test_evidence_preserves_valid_completed_attempt(
    status: OutcomeStatus, correlation: str | None
) -> None:
    evidence = replace(_evidence(), outcome_status=status, correlation_id=correlation)
    assert evidence.outcome_status is status
    assert evidence.recorded_at == _RECORDED_AT
    assert evidence.correlation_id == correlation


class _MutableTimezone(tzinfo):
    def __init__(self) -> None:
        self.offset = timedelta(0)

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return self.offset

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "mutable-test-zone"


class _FailingTimezone(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta:
        raise ValueError("private-timezone-diagnostic")

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "failing-test-zone"


def test_completion_instant_is_immutable_even_with_mutable_input_timezone() -> None:
    zone = _MutableTimezone()
    timestamp = _RECORDED_AT.replace(tzinfo=zone)
    evidence = replace(_evidence(), recorded_at=timestamp)
    zone.offset = timedelta(hours=2)
    assert evidence.recorded_at.utcoffset() == timedelta(0)
    assert evidence.recorded_at == _RECORDED_AT


def test_invalid_timezone_validation_does_not_expose_private_exception_context() -> (
    None
):
    timestamp = _RECORDED_AT.replace(tzinfo=_FailingTimezone())
    with pytest.raises(DeliveryEvidenceValidationError) as caught:
        replace(_evidence(), recorded_at=timestamp)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert "private-timezone-diagnostic" not in repr(caught.value)


def test_review_f5_exact_completed_outcome_members_and_representations() -> None:
    assert {
        name: member.value for name, member in OutcomeStatus.__members__.items()
    } == {
        "ACKNOWLEDGED": "acknowledged",
        "RECOVERABLE_FAILURE": "recoverable_failure",
        "UNKNOWN": "unknown",
        "TERMINAL_FAILURE": "terminal_failure",
    }
