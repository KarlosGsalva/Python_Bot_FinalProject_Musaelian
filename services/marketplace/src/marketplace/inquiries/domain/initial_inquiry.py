"""Pure initial inquiry domain values and acceptance rules (INQ-03a)."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import NoReturn, Protocol
from unicodedata import category
from uuid import UUID

from marketplace.identity.domain.permissions import is_resource_owner
from marketplace.identity.domain.values import UserId
from marketplace.inquiries.domain.direct_contact import (
    InquiryValidationError,
    validate_moderation_listing,
)
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
    evaluate_public_eligibility,
)
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import (
    ListingId,
    ListingValidationError,
    SubmissionId,
)

_MAX_MESSAGE_LENGTH = 1000
_FORBIDDEN_TEXT_CATEGORIES = frozenset({"Cc", "Zl", "Zp", "Cs"})
_SUBMISSION_KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
_CORRELATION_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}", re.ASCII)


class _HasUuidValue(Protocol):
    @property
    def value(self) -> UUID: ...


class InquiryListingUnavailableError(RuntimeError):
    """The target listing is missing or does not satisfy LST-005 eligibility."""


class SelfInquiryNotAllowedError(RuntimeError):
    """A listing owner cannot initiate an inquiry against their own listing (I2.3)."""


class RecipientMismatchError(RuntimeError):
    """An untrusted recipient claim disagrees with the authoritative listing owner."""


def _raise_domain(error: Exception) -> NoReturn:
    try:
        raise error from None
    except Exception as caught:
        caught.__context__ = None
        raise


def _fail(message: str) -> NoReturn:
    _raise_domain(InquiryValidationError(message))


def _require_exact_uuid(value: UUID, label: str) -> UUID:
    if type(value) is not UUID:
        _fail(f"{label} must be a UUID")
    return value


def _require_id[T: _HasUuidValue](
    value: T | None, expected_type: type[T], label: str
) -> T:
    if not isinstance(value, expected_type) or type(value) is not expected_type:
        _fail(f"A validated {label} is required")
    if type(value.value) is not UUID:
        _fail(f"A validated {label} is required")
    return value


def normalize_inquiry_message_text(raw: str) -> str:
    """Normalize and validate plain multiline Unicode inquiry text (I2.1)."""
    if type(raw) is not str:
        _fail("Inquiry message text must be a string")
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    if any(
        category(char) in _FORBIDDEN_TEXT_CATEGORIES and char != "\n"
        for char in normalized
    ):
        _fail("Inquiry message text contains a forbidden character")
    trimmed = normalized.strip()
    if not 1 <= len(trimmed) <= _MAX_MESSAGE_LENGTH:
        _fail("Inquiry message text must contain 1 to 1000 characters")
    return trimmed


def validate_correlation_id(value: str | None) -> str | None:
    """Validate optional opaque correlation metadata without leaking raw input."""
    if value is None:
        return None
    if type(value) is not str or _CORRELATION_ID_RE.fullmatch(value) is None:
        _fail("Invalid inquiry correlation ID")
    return value


def require_inquiry_utc(timestamp: datetime, name: str = "timestamp") -> datetime:
    """Require an exact UTC-aware datetime and normalize its tzinfo to UTC."""
    if type(timestamp) is not datetime or timestamp.utcoffset() != timedelta(0):
        _fail(f"{name} must be a UTC-aware datetime")
    return timestamp.astimezone(UTC)


@dataclass(frozen=True, slots=True, repr=False)
class InquiryMessageText:
    """Canonical plain multiline Unicode inquiry message text (I2.1)."""

    value: str

    def __post_init__(self) -> None:
        if normalize_inquiry_message_text(self.value) != self.value:
            _fail("Inquiry message text must already be canonical")

    @classmethod
    def from_raw(cls, raw: str) -> InquiryMessageText:
        return cls(normalize_inquiry_message_text(raw))


@dataclass(frozen=True, slots=True)
class ConversationId:
    value: UUID

    def __post_init__(self) -> None:
        _require_exact_uuid(self.value, "Conversation ID")


@dataclass(frozen=True, slots=True)
class InquiryMessageId:
    value: UUID

    def __post_init__(self) -> None:
        _require_exact_uuid(self.value, "Inquiry message ID")


@dataclass(frozen=True, slots=True)
class InquiryNotificationIntentId:
    value: UUID

    def __post_init__(self) -> None:
        _require_exact_uuid(self.value, "Inquiry notification intent ID")


@dataclass(frozen=True, slots=True, repr=False)
class InquirySubmissionKey:
    """Opaque core input abstraction for identifiable inquiry submissions (INQ-009)."""

    value: str

    def __post_init__(self) -> None:
        if (
            type(self.value) is not str
            or _SUBMISSION_KEY_RE.fullmatch(self.value) is None
        ):
            _fail("Invalid inquiry submission key")


class InquiryOperationKind(Enum):
    NEW_INQUIRY = "NEW_INQUIRY"


class InquiryNotificationCategory(Enum):
    INQUIRY_RECEIVED = "INQUIRY_RECEIVED"


def _validate_message_text(text: InquiryMessageText) -> None:
    if type(text) is not InquiryMessageText:
        _fail("A validated inquiry message text is required")
    if normalize_inquiry_message_text(text.value) != text.value:
        _fail("Inquiry message text must already be canonical")


def _validate_conversation(conversation: InquiryConversation) -> datetime:
    if type(conversation) is not InquiryConversation:
        _fail("A validated inquiry conversation is required")
    _require_id(conversation.conversation_id, ConversationId, "conversation ID")
    _require_id(conversation.listing_id, ListingId, "listing ID")
    _require_id(conversation.renter_user_id, UserId, "renter user ID")
    _require_id(conversation.owner_user_id, UserId, "owner user ID")
    if conversation.renter_user_id == conversation.owner_user_id:
        _fail("Conversation renter and owner must be distinct")
    return require_inquiry_utc(conversation.created_at, "created_at")


def _validate_message(message: InquiryMessage) -> datetime:
    if type(message) is not InquiryMessage:
        _fail("A validated inquiry message is required")
    _require_id(message.message_id, InquiryMessageId, "message ID")
    _require_id(message.conversation_id, ConversationId, "conversation ID")
    _require_id(message.listing_id, ListingId, "listing ID")
    _require_id(message.sender_user_id, UserId, "sender user ID")
    _require_id(message.recipient_user_id, UserId, "recipient user ID")
    if message.sender_user_id == message.recipient_user_id:
        _fail("Message sender and recipient must be distinct")
    _validate_message_text(message.text)
    if message.operation_kind is not InquiryOperationKind.NEW_INQUIRY:
        _fail("Initial inquiry message requires NEW_INQUIRY operation kind")
    return require_inquiry_utc(message.created_at, "created_at")


def _validate_notification_intent(intent: InquiryNotificationIntent) -> datetime:
    if type(intent) is not InquiryNotificationIntent:
        _fail("A validated inquiry notification intent is required")
    _require_id(intent.intent_id, InquiryNotificationIntentId, "notification intent ID")
    if intent.category is not InquiryNotificationCategory.INQUIRY_RECEIVED:
        _fail("Initial inquiry notification requires INQUIRY_RECEIVED category")
    _require_id(intent.conversation_id, ConversationId, "conversation ID")
    _require_id(intent.message_id, InquiryMessageId, "message ID")
    _require_id(intent.listing_id, ListingId, "listing ID")
    _require_id(intent.recipient_user_id, UserId, "recipient user ID")
    validate_correlation_id(intent.correlation_id)
    return require_inquiry_utc(intent.occurred_at, "occurred_at")


def _validate_acceptance_bindings(
    conversation: InquiryConversation,
    message: InquiryMessage,
    intent: InquiryNotificationIntent,
) -> None:
    if (
        message.conversation_id != conversation.conversation_id
        or intent.conversation_id != conversation.conversation_id
    ):
        _fail("Acceptance conversation IDs must match")
    if (
        message.listing_id != conversation.listing_id
        or intent.listing_id != conversation.listing_id
    ):
        _fail("Acceptance listing IDs must match")
    if message.sender_user_id != conversation.renter_user_id:
        _fail("Message sender must match conversation renter")
    if (
        message.recipient_user_id != conversation.owner_user_id
        or intent.recipient_user_id != conversation.owner_user_id
    ):
        _fail("Acceptance recipient must match conversation owner")
    if intent.message_id != message.message_id:
        _fail("Notification intent must match accepted message")


def _validate_acceptance_timestamps(
    conversation_created_at: datetime,
    message_created_at: datetime,
    intent_occurred_at: datetime,
    *,
    created_conversation: bool,
) -> None:
    if intent_occurred_at != message_created_at:
        _fail("Notification intent timestamp must match message timestamp")
    if message_created_at < conversation_created_at:
        _fail("Message timestamp cannot precede conversation creation")
    if created_conversation and conversation_created_at != message_created_at:
        _fail("New conversation timestamp must match initial message timestamp")


@dataclass(frozen=True, slots=True)
class InquiryConversation:
    """Canonical inquiry thread per (listing_id, renter_user_id) (I2.2)."""

    conversation_id: ConversationId
    listing_id: ListingId
    renter_user_id: UserId
    owner_user_id: UserId
    created_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "created_at", _validate_conversation(self))


@dataclass(frozen=True, slots=True, repr=False)
class InquiryMessage:
    """Accepted initial private inquiry message (INQ-003, I2.1–I2.3)."""

    message_id: InquiryMessageId
    conversation_id: ConversationId
    listing_id: ListingId
    sender_user_id: UserId
    recipient_user_id: UserId
    text: InquiryMessageText
    created_at: datetime
    operation_kind: InquiryOperationKind = InquiryOperationKind.NEW_INQUIRY

    def __post_init__(self) -> None:
        object.__setattr__(self, "created_at", _validate_message(self))


@dataclass(frozen=True, slots=True)
class InquiryNotificationIntent:
    """Privacy-minimized INQUIRY_RECEIVED notification intent (INQ-006, I4.1–I4.2)."""

    intent_id: InquiryNotificationIntentId
    category: InquiryNotificationCategory
    conversation_id: ConversationId
    message_id: InquiryMessageId
    listing_id: ListingId
    recipient_user_id: UserId
    occurred_at: datetime
    correlation_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "occurred_at", _validate_notification_intent(self))


@dataclass(frozen=True, slots=True, repr=False)
class InitialInquiryAcceptance:
    """Consistent domain bundle produced by accepting an initial inquiry."""

    conversation: InquiryConversation
    message: InquiryMessage
    notification_intent: InquiryNotificationIntent
    created_conversation: bool

    def __post_init__(self) -> None:
        if type(self.created_conversation) is not bool:
            _fail("created_conversation must be a boolean")
        conv_at = _validate_conversation(self.conversation)
        msg_at = _validate_message(self.message)
        intent_at = _validate_notification_intent(self.notification_intent)
        _validate_acceptance_bindings(
            self.conversation, self.message, self.notification_intent
        )
        _validate_acceptance_timestamps(
            conv_at,
            msg_at,
            intent_at,
            created_conversation=self.created_conversation,
        )


def _validate_moderation_state(listing: ModerationListing) -> ListingAvailabilityState:
    if type(listing.status) is not ListingStatus:
        _fail("A valid listing status is required")
    if listing.status is not ListingStatus.APPROVED and listing.is_active:
        _fail("Only approved listings can be active")
    if listing.status is ListingStatus.PENDING_MODERATION:
        _require_id(listing.active_submission_id, SubmissionId, "active submission ID")
    elif listing.active_submission_id is not None:
        _fail("Only pending listings may carry an active submission ID")
    try:
        return listing.availability()
    except ListingValidationError:
        _fail("Invalid listing availability state")


def _validate_listing_for_inquiry(
    listing: ModerationListing, requested_listing_id: ListingId
) -> ListingAvailabilityState:
    validate_moderation_listing(listing)
    availability = _validate_moderation_state(listing)
    if listing.listing_id != requested_listing_id:
        _fail("Listing does not match requested listing ID")
    return availability


def _resolve_conversation(
    existing_conversation: InquiryConversation | None,
    *,
    conversation_id: ConversationId,
    listing_id: ListingId,
    renter_user_id: UserId,
    owner_user_id: UserId,
    accepted_at: datetime,
) -> tuple[InquiryConversation, bool]:
    if existing_conversation is None:
        created = InquiryConversation(
            conversation_id, listing_id, renter_user_id, owner_user_id, accepted_at
        )
        return created, True
    existing_created_at = _validate_conversation(existing_conversation)
    if (
        existing_conversation.listing_id != listing_id
        or existing_conversation.renter_user_id != renter_user_id
        or existing_conversation.owner_user_id != owner_user_id
    ):
        _fail("Existing conversation does not match inquiry listing or participants")
    if accepted_at < existing_created_at:
        _fail("Inquiry timestamp cannot precede conversation creation")
    return existing_conversation, False


def _require_eligible_recipient(
    listing: ModerationListing | None,
    *,
    requested_listing_id: ListingId,
    sender_user_id: UserId,
    claimed_recipient_user_id: UserId | None,
) -> UserId:
    unavailable_msg = "Listing is not eligible for inquiries"
    if listing is None:
        _raise_domain(InquiryListingUnavailableError(unavailable_msg))
    availability = _validate_listing_for_inquiry(listing, requested_listing_id)
    if not evaluate_public_eligibility(availability).is_eligible:
        _raise_domain(InquiryListingUnavailableError(unavailable_msg))
    recipient_user_id = listing.owner_user_id
    if is_resource_owner(sender_user_id, recipient_user_id):
        _raise_domain(
            SelfInquiryNotAllowedError(
                "Listing owner cannot send an inquiry to their own listing"
            )
        )
    if (
        claimed_recipient_user_id is not None
        and claimed_recipient_user_id != recipient_user_id
    ):
        _raise_domain(
            RecipientMismatchError(
                "Recipient does not match the authoritative listing owner"
            )
        )
    return recipient_user_id


def _build_acceptance(
    conversation: InquiryConversation,
    *,
    created_conversation: bool,
    message_id: InquiryMessageId,
    intent_id: InquiryNotificationIntentId,
    text: InquiryMessageText,
    accepted_at: datetime,
    correlation_id: str | None,
) -> InitialInquiryAcceptance:
    conv_id = conversation.conversation_id
    listing_id = conversation.listing_id
    owner_id = conversation.owner_user_id
    message = InquiryMessage(
        message_id,
        conv_id,
        listing_id,
        conversation.renter_user_id,
        owner_id,
        text,
        accepted_at,
    )
    intent = InquiryNotificationIntent(
        intent_id,
        InquiryNotificationCategory.INQUIRY_RECEIVED,
        conv_id,
        message.message_id,
        listing_id,
        owner_id,
        accepted_at,
        correlation_id,
    )
    return InitialInquiryAcceptance(conversation, message, intent, created_conversation)


def accept_initial_inquiry(
    *,
    requested_listing_id: ListingId,
    listing: ModerationListing | None,
    sender_user_id: UserId,
    text: InquiryMessageText,
    existing_conversation: InquiryConversation | None,
    conversation_id: ConversationId,
    message_id: InquiryMessageId,
    intent_id: InquiryNotificationIntentId,
    accepted_at: datetime,
    claimed_recipient_user_id: UserId | None = None,
    correlation_id: str | None = None,
) -> InitialInquiryAcceptance:
    """Validate listing/participant invariants and build initial inquiry records."""
    _require_id(requested_listing_id, ListingId, "requested listing ID")
    _require_id(sender_user_id, UserId, "sender user ID")
    _validate_message_text(text)
    _require_id(conversation_id, ConversationId, "conversation ID")
    _require_id(message_id, InquiryMessageId, "message ID")
    _require_id(intent_id, InquiryNotificationIntentId, "notification intent ID")
    accepted_utc = require_inquiry_utc(accepted_at, "accepted_at")
    if claimed_recipient_user_id is not None:
        _require_id(claimed_recipient_user_id, UserId, "claimed recipient user ID")
    validated_correlation = validate_correlation_id(correlation_id)

    recipient_user_id = _require_eligible_recipient(
        listing,
        requested_listing_id=requested_listing_id,
        sender_user_id=sender_user_id,
        claimed_recipient_user_id=claimed_recipient_user_id,
    )
    conversation, created = _resolve_conversation(
        existing_conversation,
        conversation_id=conversation_id,
        listing_id=requested_listing_id,
        renter_user_id=sender_user_id,
        owner_user_id=recipient_user_id,
        accepted_at=accepted_utc,
    )
    return _build_acceptance(
        conversation,
        created_conversation=created,
        message_id=message_id,
        intent_id=intent_id,
        text=text,
        accepted_at=accepted_utc,
        correlation_id=validated_correlation,
    )
