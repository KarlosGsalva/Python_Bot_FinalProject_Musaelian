"""Internal application ports for pre-attempt revalidation and Telegram delivery."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, Self

from notification.delivery.domain import values as v
from notification.delivery.domain.classification import Failure
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.domain.values import NotificationCategory as Category


def _opt_correlation(value: str | None) -> None:
    if value is not None:
        v.require_machine_code(value)


@dataclass(frozen=True, slots=True)
class ModerationContext:
    """Sanitized rendering context returned by Marketplace revalidation."""

    category: Category
    listing_title: str = field(repr=False)
    is_public_eligible: bool | None = None
    rejection_reason_code: str | None = None
    rejection_reason_text: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        v.require_type(self.category, Category)
        v.require(type(self.listing_title) is str and bool(self.listing_title.strip()))
        if self.category is Category.LISTING_MODERATION_APPROVED:
            v.require_type(self.is_public_eligible, bool)
            v.require(self.rejection_reason_code is self.rejection_reason_text is None)
            return
        v.require(self.is_public_eligible is None)
        v.require_machine_code(self.rejection_reason_code)
        text = self.rejection_reason_text
        v.require(type(text) is str and bool(text.strip()))


@dataclass(frozen=True, slots=True)
class RevalidationRequest:
    source_event_id: v.SourceEventId
    category: Category
    recipient_user_id: v.RecipientUserId
    target_entity_id: v.TargetEntityId
    content_version: int
    correlation_id: str | None = None

    def __post_init__(self) -> None:
        v.require_type(self.source_event_id, v.SourceEventId)
        v.require_type(self.category, Category)
        v.require_type(self.recipient_user_id, v.RecipientUserId)
        v.require_type(self.target_entity_id, v.TargetEntityId)
        v.require_positive_int(self.content_version)
        _opt_correlation(self.correlation_id)

    @classmethod
    def from_intent(cls, i: v.LogicalNotificationIntent) -> Self:
        v.require_type(i, v.LogicalNotificationIntent)
        return cls(
            i.source_event_id,
            i.category,
            i.recipient_user_id,
            i.target_entity_id,
            i.content_version,
            i.correlation_id,
        )


@dataclass(frozen=True, slots=True)
class RevalidationApproved:
    """Internal validated port contract; NTF-19/19a must bind from Marketplace."""

    source_event_id: v.SourceEventId
    recipient_user_id: v.RecipientUserId
    target_entity_id: v.TargetEntityId
    content_version: int
    destination_id: v.TelegramDestinationId = field(repr=False)
    context: ModerationContext = field(repr=False)

    def __post_init__(self) -> None:
        v.require_type(self.source_event_id, v.SourceEventId)
        v.require_type(self.recipient_user_id, v.RecipientUserId)
        v.require_type(self.target_entity_id, v.TargetEntityId)
        v.require_positive_int(self.content_version)
        v.require_type(self.destination_id, v.TelegramDestinationId)
        v.require_type(self.context, ModerationContext)

    def matches_request(self, req: RevalidationRequest) -> bool:
        return (
            self.source_event_id == req.source_event_id
            and self.context.category is req.category
            and self.recipient_user_id == req.recipient_user_id
            and self.target_entity_id == req.target_entity_id
            and self.content_version == req.content_version
        )


@dataclass(frozen=True, slots=True)
class RevalidationDenied:
    reason_code: str

    def __post_init__(self) -> None:
        v.require_machine_code(self.reason_code)


@dataclass(frozen=True, slots=True)
class RevalidationUnavailable:
    failure: Failure

    def __post_init__(self) -> None:
        v.require_type(self.failure, Failure)
        v.require(self.failure.outcome is None)


type RevalidationResult = (
    RevalidationApproved | RevalidationDenied | RevalidationUnavailable
)


@dataclass(frozen=True, slots=True)
class TelegramSendRequest:
    job_id: v.NotificationJobId
    attempt_id: v.DeliveryAttemptId
    attempt_number: int
    destination_id: v.TelegramDestinationId = field(repr=False)
    category: Category
    target_entity_id: v.TargetEntityId
    content_version: int
    correlation_id: str | None
    context: ModerationContext = field(repr=False)

    def __post_init__(self) -> None:
        v.require_type(self.job_id, v.NotificationJobId)
        v.require_type(self.attempt_id, v.DeliveryAttemptId)
        v.require_positive_int(self.attempt_number)
        v.require_type(self.destination_id, v.TelegramDestinationId)
        v.require_type(self.category, Category)
        v.require_type(self.target_entity_id, v.TargetEntityId)
        v.require_positive_int(self.content_version)
        _opt_correlation(self.correlation_id)
        v.require_type(self.context, ModerationContext)
        v.require(self.context.category is self.category)

    @classmethod
    def from_active_job(cls, job: Job, context: ModerationContext) -> Self:
        v.require_type(job, Job)
        v.require(job.status is v.DeliveryOutcome.IN_PROGRESS)
        att = job.attempts[-1]
        i = job.intent
        return cls(
            job.job_id,
            att.attempt_id,
            att.attempt_number,
            att.destination_id,
            i.category,
            i.target_entity_id,
            i.content_version,
            i.correlation_id,
            context,
        )


@dataclass(frozen=True, slots=True)
class TelegramSendAccepted:
    telegram_message_id: v.TelegramMessageId
    acknowledged_at: datetime

    def __post_init__(self) -> None:
        v.require_type(self.telegram_message_id, v.TelegramMessageId)
        object.__setattr__(self, "acknowledged_at", v.utc(self.acknowledged_at))


@dataclass(frozen=True, slots=True)
class TelegramSendFailed:
    failure: Failure

    def __post_init__(self) -> None:
        v.require_type(self.failure, Failure)
        v.require(self.failure.outcome is not None)


type TelegramSendResult = TelegramSendAccepted | TelegramSendFailed


class DeliveryRevalidator(Protocol):
    async def revalidate(self, request: RevalidationRequest) -> RevalidationResult: ...


class TelegramDeliveryTransport(Protocol):
    async def send(self, request: TelegramSendRequest) -> TelegramSendResult: ...


class ReturnOutcomePolicy(Protocol):
    def requires_return_outcome(self, intent: v.LogicalNotificationIntent) -> bool: ...


class DefaultReturnOutcomePolicy:
    def requires_return_outcome(self, intent: v.LogicalNotificationIntent) -> bool:
        return intent.requires_return_outcome
