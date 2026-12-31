"""Domain contract for returned delivery evidence."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID, SafeUUID


class DeliveryEvidenceValidationError(ValueError):
    """Invalid returned delivery evidence."""


def _require_type(value: object, expected: type) -> None:
    if type(value) is not expected:
        raise DeliveryEvidenceValidationError("Invalid delivery evidence type")


@dataclass(frozen=True, slots=True)
class _UUIDIdentity:
    value: UUID

    def __post_init__(self) -> None:
        _require_type(self.value, UUID)
        number = getattr(self.value, "int", None)
        if type(number) is not int or not 0 <= number < 2**128:
            raise DeliveryEvidenceValidationError("Invalid delivery evidence UUID")
        _require_type(getattr(self.value, "is_safe", None), SafeUUID)


class OutcomeEventId(_UUIDIdentity):
    __slots__ = ()


class SourceEventId(_UUIDIdentity):
    __slots__ = ()


class DeliveryJobId(_UUIDIdentity):
    __slots__ = ()


class AttemptId(_UUIDIdentity):
    __slots__ = ()


class OutcomeStatus(StrEnum):
    ACKNOWLEDGED = "acknowledged"
    RECOVERABLE_FAILURE = "recoverable_failure"
    UNKNOWN = "unknown"
    TERMINAL_FAILURE = "terminal_failure"


def _normalize_utc(value: datetime) -> datetime:
    _require_type(value, datetime)
    try:
        offset = value.utcoffset()
    except Exception:
        offset = None
    if offset != timedelta(0):
        raise DeliveryEvidenceValidationError("Completion timestamp must be UTC")
    return value.replace(tzinfo=UTC)


def _require_correlation(value: str | None) -> None:
    if value is not None and (
        type(value) is not str or re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value) is None
    ):
        raise DeliveryEvidenceValidationError("Invalid correlation ID")


@dataclass(frozen=True, slots=True)
class ReturnedDeliveryEvidence:
    """Contract for one completed delivery attempt."""

    outcome_event_id: OutcomeEventId
    source_event_id: SourceEventId
    delivery_job_id: DeliveryJobId
    attempt_id: AttemptId
    category: str
    outcome_status: OutcomeStatus
    recorded_at: datetime
    correlation_id: str | None

    def __post_init__(self) -> None:
        _require_type(self.outcome_event_id, OutcomeEventId)
        _require_type(self.source_event_id, SourceEventId)
        _require_type(self.delivery_job_id, DeliveryJobId)
        _require_type(self.attempt_id, AttemptId)
        _require_type(self.category, str)
        if not self.category:
            raise DeliveryEvidenceValidationError("Invalid delivery category")
        _require_type(self.outcome_status, OutcomeStatus)
        object.__setattr__(self, "recorded_at", _normalize_utc(self.recorded_at))
        _require_correlation(self.correlation_id)
