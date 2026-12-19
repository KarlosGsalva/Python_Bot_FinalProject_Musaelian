from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import cast
from uuid import UUID, SafeUUID

import pytest

from notification.delivery.domain.values import (
    DeliveryAttemptId,
    LogicalNotificationIntent,
    NotificationCategory,
    NotificationJobId,
    NotificationValidationError,
    RecipientUserId,
    SourceEventId,
    TargetEntityId,
    TelegramDestinationId,
    TelegramMessageId,
)

WHEN = datetime(2026, 12, 20, tzinfo=UTC)
APPROVED = "listing.moderation.approved.v1"
REJECTED = "listing.moderation.rejected.v1"


@pytest.fixture
def intent() -> LogicalNotificationIntent:
    return LogicalNotificationIntent(
        SourceEventId(UUID(int=1)),
        APPROVED,
        NotificationCategory.LISTING_MODERATION_APPROVED,
        RecipientUserId(UUID(int=2)),
        TargetEntityId(UUID(int=3)),
        1,
        WHEN,
    )


class UUIDSubclass(UUID):
    pass


def malformed_uuid(**fields: object) -> UUID:
    value = object.__new__(UUID)
    for name, field_value in fields.items():
        object.__setattr__(value, name, field_value)
    return value


@pytest.mark.parametrize(
    "wrapper",
    [
        NotificationJobId,
        SourceEventId,
        DeliveryAttemptId,
        RecipientUserId,
        TargetEntityId,
    ],
)
def test_canonical_uuid(
    wrapper: type[
        NotificationJobId
        | SourceEventId
        | DeliveryAttemptId
        | RecipientUserId
        | TargetEntityId
    ],
) -> None:
    for number in (0, 2**128 - 1):
        value = UUID(int=number)
        assert value.is_safe is SafeUUID.unknown
        assert wrapper(value).value == value
    for invalid in (
        UUIDSubclass(int=1),
        malformed_uuid(),
        malformed_uuid(int=True, is_safe=SafeUUID.unknown),
        malformed_uuid(int=-1, is_safe=SafeUUID.unknown),
        malformed_uuid(int=2**128, is_safe=SafeUUID.unknown),
        malformed_uuid(int=1, is_safe=-1),
        malformed_uuid(int=1),
        "private uuid value",
    ):
        with pytest.raises(NotificationValidationError) as error:
            wrapper(cast(UUID, invalid))
        assert "private uuid value" not in str(error.value)


@pytest.mark.parametrize("wrapper", [TelegramDestinationId, TelegramMessageId])
def test_positive_integer(
    wrapper: type[TelegramDestinationId | TelegramMessageId],
) -> None:
    assert wrapper(40473).value == 40473
    for value in (True, 0, -1, "private destination"):
        with pytest.raises(NotificationValidationError) as error:
            wrapper(cast(int, value))
        assert "private destination" not in str(error.value)
    assert "40473" not in repr(TelegramDestinationId(40473))


def test_intent_normalizes_zero_offset(intent: LogicalNotificationIntent) -> None:
    zero_offset = timezone(timedelta(0), "zero")
    normalized = replace(
        intent,
        occurred_at=WHEN.astimezone(zero_offset),
        correlation_id="a.Z_9-" * 10 + "ABCD",
    )
    assert normalized.occurred_at == WHEN
    assert normalized.occurred_at.tzinfo is UTC


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_event_id", SourceEventId),
        ("recipient_user_id", TargetEntityId(UUID(int=2))),
        ("target_entity_id", RecipientUserId(UUID(int=3))),
        ("content_version", True),
        ("content_version", -1),
        ("content_version", 0),
        ("occurred_at", "private timestamp"),
        ("occurred_at", WHEN.replace(tzinfo=None)),
        ("occurred_at", WHEN.astimezone(timezone(timedelta(hours=1)))),
        ("correlation_id", 9),
        ("correlation_id", ""),
        ("correlation_id", "x" * 65),
        ("correlation_id", "private correlation\n"),
    ],
)
def test_intent_rejects_invalid_values(
    intent: LogicalNotificationIntent,
    field: str,
    value: object,
) -> None:
    with pytest.raises(NotificationValidationError) as error:
        replace(intent, **{field: value})
    assert "private" not in str(error.value)


def test_moderation_events_are_forward_only(intent: LogicalNotificationIntent) -> None:
    rejected = replace(
        intent,
        source_event_type=REJECTED,
        category=NotificationCategory.LISTING_MODERATION_REJECTED,
    )
    assert intent.requires_return_outcome is False
    assert rejected.requires_return_outcome is False
    for value in (True, 1, "false"):
        with pytest.raises(TypeError):
            replace(intent, **{"requires_return_outcome": value})


@pytest.mark.parametrize(
    ("category", "event_type"),
    [
        (NotificationCategory.LISTING_MODERATION_APPROVED, REJECTED),
        (NotificationCategory.LISTING_MODERATION_REJECTED, APPROVED),
        (
            NotificationCategory.LISTING_MODERATION_APPROVED,
            "listing.moderation.approved.v2",
        ),
        (
            NotificationCategory.LISTING_MODERATION_APPROVED,
            "listing.availability.changed.v1",
        ),
        (NotificationCategory.LISTING_MODERATION_APPROVED, "private event type"),
        (NotificationCategory.LISTING_MODERATION_APPROVED, None),
        (APPROVED, APPROVED),
    ],
)
def test_intent_rejects_noncanonical_event_binding(
    intent: LogicalNotificationIntent,
    category: object,
    event_type: object,
) -> None:
    with pytest.raises(NotificationValidationError) as error:
        replace(intent, **{"category": category, "source_event_type": event_type})
    assert "private event type" not in str(error.value)


def test_invalid_timezone_cannot_leak_exception_text(
    intent: LogicalNotificationIntent,
) -> None:
    class InvalidTimezone(tzinfo):
        def utcoffset(self, dt: datetime | None) -> timedelta:
            raise ValueError("private timezone details")

        def tzname(self, dt: datetime | None) -> str:
            return "invalid"

        def dst(self, dt: datetime | None) -> timedelta:
            return timedelta(0)

    with pytest.raises(NotificationValidationError) as error:
        replace(intent, occurred_at=WHEN.replace(tzinfo=InvalidTimezone()))
    assert "private timezone details" not in str(error.value)
    assert error.value.__suppress_context__
