"""Notification identities and versioned logical intent."""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum, auto
from uuid import UUID, SafeUUID


class NotificationValidationError(ValueError):
    """Invalid notification domain data."""


class NotificationStateError(RuntimeError):
    """Illegal delivery lifecycle transition."""


def require(condition: bool, message: str = "Invalid notification data") -> None:
    if not condition:
        raise NotificationValidationError(message)


def require_state(condition: bool) -> None:
    if not condition:
        raise NotificationStateError("Delivery transition unavailable")


def require_type(value: object, expected: type) -> None:
    require(type(value) is expected)


def require_positive_int(value: object) -> None:
    require(type(value) is int and value > 0, "Expected a positive integer")


def utc(value: datetime | None) -> datetime:
    if type(value) is not datetime:
        raise NotificationValidationError("Expected a UTC timestamp")
    try:
        offset = value.utcoffset()
    except Exception:
        raise NotificationValidationError("Invalid timezone offset") from None
    require(offset == timedelta(0), "Expected a UTC timestamp")
    return value.replace(tzinfo=UTC)


def at_or_after(value: datetime | None, earliest: datetime) -> datetime:
    normalized = utc(value)
    require(normalized >= earliest, "Timestamp precedes prior activity")
    return normalized


def require_machine_code(value: object) -> None:
    """Use controlled codes, never raw provider errors, exception text, user
    input, credentials or contact values.
    """
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value):
        raise NotificationValidationError("Invalid machine code or correlation ID")


@dataclass(frozen=True, slots=True)
class _UUIDIdentity:
    value: UUID

    def __post_init__(self) -> None:
        require_type(self.value, UUID)
        number = getattr(self.value, "int", None)
        if type(number) is not int or not 0 <= number < 2**128:
            raise NotificationValidationError("Invalid UUID integer")
        require_type(getattr(self.value, "is_safe", None), SafeUUID)


class NotificationJobId(_UUIDIdentity):
    __slots__ = ()


class SourceEventId(_UUIDIdentity):
    __slots__ = ()


class DeliveryAttemptId(_UUIDIdentity):
    __slots__ = ()


class ReturnOutcomeEventId(_UUIDIdentity):
    __slots__ = ()


class RecipientUserId(_UUIDIdentity):
    __slots__ = ()


class TargetEntityId(_UUIDIdentity):
    __slots__ = ()


@dataclass(frozen=True, slots=True)
class _TelegramId:
    value: int

    def __post_init__(self) -> None:
        require_positive_int(self.value)


class TelegramMessageId(_TelegramId):
    __slots__ = ()


@dataclass(frozen=True, slots=True)
class TelegramDestinationId(_TelegramId):
    value: int = field(repr=False)


class DeliveryChannel(StrEnum):
    TELEGRAM = auto()


class NotificationCategory(StrEnum):
    LISTING_MODERATION_APPROVED = "listing.moderation.approved.v1"
    LISTING_MODERATION_REJECTED = "listing.moderation.rejected.v1"


class DeliveryOutcome(StrEnum):
    PENDING = auto()
    IN_PROGRESS = auto()
    ACKNOWLEDGED = auto()
    RECOVERABLE_FAILURE = auto()
    UNKNOWN = auto()
    TERMINAL_FAILURE = auto()
    SUPPRESSED = auto()


@dataclass(frozen=True, slots=True)
class LogicalNotificationIntent:
    source_event_id: SourceEventId
    source_event_type: str
    category: NotificationCategory
    recipient_user_id: RecipientUserId
    target_entity_id: TargetEntityId
    content_version: int
    occurred_at: datetime
    correlation_id: str | None = None

    def __post_init__(self) -> None:
        require_type(self.source_event_type, str)
        require_type(self.category, NotificationCategory)
        require(self.source_event_type == self.category.value)
        require_type(self.source_event_id, SourceEventId)
        require_type(self.recipient_user_id, RecipientUserId)
        require_type(self.target_entity_id, TargetEntityId)
        require_positive_int(self.content_version)
        object.__setattr__(self, "occurred_at", utc(self.occurred_at))
        if self.correlation_id is not None:
            require_machine_code(self.correlation_id)

    @property
    def requires_return_outcome(self) -> bool:
        return {
            NotificationCategory.LISTING_MODERATION_APPROVED: False,
            NotificationCategory.LISTING_MODERATION_REJECTED: False,
        }[self.category]
