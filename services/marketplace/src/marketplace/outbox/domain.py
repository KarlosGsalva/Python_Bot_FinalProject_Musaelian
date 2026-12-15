"""Validated, immutable Marketplace outbox events."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from json import dumps
from types import MappingProxyType
from typing import Any
from uuid import UUID

_REQUIRED_TIMES = ("occurred_at", "created_at", "next_attempt_at")


class OutboxValidationError(ValueError):
    """An outbox field violates the persistence contract."""


@dataclass(frozen=True, slots=True)
class OutboxEventId:
    value: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.value, UUID):
            raise OutboxValidationError("Outbox event ID must be a UUID")


class OutboxStatus(Enum):
    PENDING = "PENDING"
    PUBLISHED = "PUBLISHED"


def normalize_outbox_label(value: str, name: str, maximum: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum:
        raise OutboxValidationError(f"{name} must have 1 to {maximum} characters")
    return value.strip()


def normalize_outbox_timestamp(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise OutboxValidationError(f"{name} must use UTC")
    return value.astimezone(UTC)


def require_outbox_count(value: int, name: str, minimum: int) -> None:
    if type(value) is not int or value < minimum:
        raise OutboxValidationError(f"{name} must be an integer of at least {minimum}")


def _freeze_json_value(value: object) -> object:
    if isinstance(value, Mapping):
        snapshot: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings")
            snapshot[key] = _freeze_json_value(item)
        return MappingProxyType(snapshot)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json_value(item) for item in value)
    dumps(value, allow_nan=False)
    return value


@dataclass(frozen=True, slots=True)
class OutboxEvent:
    event_id: OutboxEventId
    event_type: str
    aggregate_type: str
    aggregate_id: UUID
    routing_key: str
    # Accept a mapping and retain an immutable snapshot, including nested values.
    payload: Mapping[str, Any] = field(repr=False)
    occurred_at: datetime
    created_at: datetime
    next_attempt_at: datetime
    correlation_id: str | None = None
    status: OutboxStatus = OutboxStatus.PENDING
    published_at: datetime | None = None
    publish_attempts: int = 0
    locked_by: str | None = None
    lease_expires_at: datetime | None = None
    last_error_code: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, OutboxEventId):
            raise OutboxValidationError("event_id must be an OutboxEventId")
        if not isinstance(self.aggregate_id, UUID):
            raise OutboxValidationError("aggregate_id must be a UUID")
        if not isinstance(self.status, OutboxStatus):
            raise OutboxValidationError("status must be an OutboxStatus")
        if self.correlation_id is not None and (
            not isinstance(self.correlation_id, str)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", self.correlation_id)
        ):
            raise OutboxValidationError("Invalid outbox correlation_id")
        require_outbox_count(self.publish_attempts, "publish_attempts", 0)
        self._normalize_fields()
        self._validate_state()
        if not isinstance(self.payload, Mapping):
            raise OutboxValidationError("Outbox payload must be a JSON object")
        try:
            object.__setattr__(self, "payload", _freeze_json_value(self.payload))
        except TypeError, ValueError, RecursionError:
            raise OutboxValidationError("Outbox payload must be valid JSON") from None

    def _normalize_fields(self) -> None:
        labels = (("event_type", 64), ("aggregate_type", 32), ("routing_key", 64))
        for name, maximum in (*labels, ("locked_by", 64), ("last_error_code", 64)):
            value = getattr(self, name)
            if value is not None or (name, maximum) in labels:
                label = normalize_outbox_label(value, name, maximum)
                object.__setattr__(self, name, label)
        for name in (*_REQUIRED_TIMES, "published_at", "lease_expires_at"):
            value = getattr(self, name)
            if value is not None or name in _REQUIRED_TIMES:
                object.__setattr__(self, name, normalize_outbox_timestamp(value, name))

    def _validate_state(self) -> None:
        if (self.locked_by is None) != (self.lease_expires_at is None) or (
            self.locked_by is not None and self.publish_attempts < 1
        ):
            raise OutboxValidationError("Invalid outbox lease fields or attempt count")
        if self.status is OutboxStatus.PENDING and self.published_at is not None:
            raise OutboxValidationError("PENDING events cannot have a publication time")
        if self.status is OutboxStatus.PUBLISHED and (
            self.published_at is None
            or self.publish_attempts < 1
            or self.locked_by is not None
        ):
            raise OutboxValidationError("PUBLISHED state requires a completed attempt")


def create_pending_outbox_event(
    *,
    event_id: OutboxEventId,
    event_type: str,
    aggregate_type: str,
    aggregate_id: UUID,
    routing_key: str,
    payload: Mapping[str, Any],
    occurred_at: datetime,
    created_at: datetime | None = None,
    correlation_id: str | None = None,
) -> OutboxEvent:
    created_at = occurred_at if created_at is None else created_at
    return OutboxEvent(
        event_id,
        event_type,
        aggregate_type,
        aggregate_id,
        routing_key,
        payload,
        occurred_at,
        created_at,
        created_at,
        correlation_id,
    )
