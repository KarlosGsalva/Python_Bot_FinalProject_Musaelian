"""Value objects and explicit evidence for publication synchronization."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum, auto
from uuid import UUID

from notification.publication.domain.values import (
    PublicationListingId,
    PublicationValidationError,
    require,
    require_machine_code,
    require_positive_int,
    require_type,
)


@dataclass(frozen=True, slots=True)
class _PublicationId:
    value: UUID

    def __post_init__(self) -> None:
        # All three identifiers use the same canonical UUID contract, not the same role.
        PublicationListingId(self.value)


@dataclass(frozen=True, slots=True)
class PublicationOperationId(_PublicationId):
    """Canonical identifier for one synchronization operation."""


@dataclass(frozen=True, slots=True)
class PublicationStepId(_PublicationId):
    """Canonical identifier for one logical step."""


@dataclass(frozen=True, slots=True)
class TelegramChatId:
    value: int

    def __post_init__(self) -> None:
        require_type(self.value, int)
        require(-(2**63) <= self.value < 2**63 and self.value != 0)


@dataclass(frozen=True, slots=True)
class TelegramChannelMessageId:
    value: int

    def __post_init__(self) -> None:
        require_positive_int(self.value)
        require(self.value < 2**63)


@dataclass(frozen=True, slots=True)
class TrustedPublicationDestination:
    channel_chat: TelegramChatId
    discussion_chat: TelegramChatId | None = None

    def __post_init__(self) -> None:
        require_type(self.channel_chat, TelegramChatId)
        if self.discussion_chat is not None:
            require_type(self.discussion_chat, TelegramChatId)
            require(self.channel_chat != self.discussion_chat)


@dataclass(frozen=True, slots=True)
class ChannelPostIdentity:
    channel_chat: TelegramChatId
    message_id: TelegramChannelMessageId

    def __post_init__(self) -> None:
        require_type(self.channel_chat, TelegramChatId)
        require_type(self.message_id, TelegramChannelMessageId)


@dataclass(frozen=True, slots=True)
class DiscussionThreadIdentity:
    channel_post: ChannelPostIdentity
    discussion_chat: TelegramChatId
    root_message_id: TelegramChannelMessageId

    def __post_init__(self) -> None:
        require_type(self.channel_post, ChannelPostIdentity)
        require_type(self.discussion_chat, TelegramChatId)
        require_type(self.root_message_id, TelegramChannelMessageId)
        require(self.channel_post.channel_chat != self.discussion_chat)


@dataclass(frozen=True, slots=True)
class StatusCommentIdentity:
    thread: DiscussionThreadIdentity
    message_id: TelegramChannelMessageId

    def __post_init__(self) -> None:
        require_type(self.thread, DiscussionThreadIdentity)
        require_type(self.message_id, TelegramChannelMessageId)
        require(self.thread.root_message_id != self.message_id)


def utc_timestamp(value: datetime) -> datetime:
    """Accept an exact aware zero-offset timestamp; never retain caller tzinfo."""
    require_type(value, datetime)
    try:
        offset = value.utcoffset()
    except Exception:
        offset = None
    if type(offset) is not timedelta or offset != timedelta(0):
        raise PublicationValidationError("Expected a UTC timestamp")
    return value.replace(tzinfo=UTC)


class StepKind(StrEnum):
    CHANNEL_POST_CREATE = auto()
    CHANNEL_POST_UPDATE = auto()
    DISCUSSION_STATUS_COMMENT = auto()
    DISCUSSION_PIN_OPERATION = auto()


class StepState(StrEnum):
    PENDING = auto()
    IN_PROGRESS = auto()
    ACKNOWLEDGED = auto()
    RECOVERABLE_FAILURE = auto()
    PERMANENT_FAILURE = auto()
    UNSUPPORTED = auto()
    UNKNOWN = auto()


@dataclass(frozen=True, slots=True)
class StepOutcomeRecord:
    """Evidence about an actual attempt, not an instruction to contact a provider."""

    step_id: PublicationStepId
    step_kind: StepKind
    attempt_number: int
    outcome: StepState
    recorded_at: datetime
    acknowledged_channel_post: ChannelPostIdentity | None = None
    acknowledged_comment: StatusCommentIdentity | None = None
    acknowledged_pin_target: StatusCommentIdentity | None = None
    error_code: str | None = None

    def __post_init__(self) -> None:
        require_type(self.step_id, PublicationStepId)
        require_type(self.step_kind, StepKind)
        require_positive_int(self.attempt_number)
        require_type(self.outcome, StepState)
        object.__setattr__(self, "recorded_at", utc_timestamp(self.recorded_at))
        require(self.outcome not in (StepState.PENDING, StepState.IN_PROGRESS))
        ack = self.outcome is StepState.ACKNOWLEDGED
        for kind, field, cls in (
            (
                StepKind.CHANNEL_POST_CREATE,
                self.acknowledged_channel_post,
                ChannelPostIdentity,
            ),
            (
                StepKind.DISCUSSION_STATUS_COMMENT,
                self.acknowledged_comment,
                StatusCommentIdentity,
            ),
            (
                StepKind.DISCUSSION_PIN_OPERATION,
                self.acknowledged_pin_target,
                StatusCommentIdentity,
            ),
        ):
            if ack and self.step_kind is kind:
                require_type(field, cls)
            else:
                require(field is None)
        if ack:
            require(self.error_code is None)
        else:
            require_machine_code(self.error_code)


@dataclass(frozen=True, slots=True)
class CapabilityLimitation:
    """Explicit established capability restriction without a new attempt."""

    operation_id: PublicationOperationId
    step_id: PublicationStepId
    step_kind: StepKind
    recorded_at: datetime
    reason_code: str

    def __post_init__(self) -> None:
        require_type(self.operation_id, PublicationOperationId)
        require_type(self.step_id, PublicationStepId)
        require_type(self.step_kind, StepKind)
        object.__setattr__(self, "recorded_at", utc_timestamp(self.recorded_at))
        require_machine_code(self.reason_code)
