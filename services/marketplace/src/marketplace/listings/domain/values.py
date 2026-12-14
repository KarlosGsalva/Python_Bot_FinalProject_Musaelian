"""Listing field values and validation."""

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum, auto
from unicodedata import category
from uuid import UUID

from marketplace.identity.domain.values import UserId


class ListingValidationError(ValueError):
    """A listing field violates the approved draft rules."""


class ListingUnset(Enum):
    VALUE = auto()


LISTING_UNSET = ListingUnset.VALUE


@dataclass(frozen=True, slots=True)
class ListingId:
    value: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.value, UUID):
            raise ListingValidationError("Listing ID must be a UUID")


class ListingCategory(Enum):
    TOOLS = "TOOLS"
    ELECTRONICS = "ELECTRONICS"
    SPORTS_OUTDOOR = "SPORTS_OUTDOOR"
    HOME_APPLIANCES = "HOME_APPLIANCES"
    EVENTS_PARTY = "EVENTS_PARTY"
    KIDS_BABY = "KIDS_BABY"
    PHOTO_VIDEO = "PHOTO_VIDEO"
    MUSIC_AUDIO = "MUSIC_AUDIO"
    TRANSPORT_ACCESSORIES = "TRANSPORT_ACCESSORIES"
    OTHER = "OTHER"


class ListingContactMode(Enum):
    IN_BOT_ONLY = "IN_BOT_ONLY"
    IN_BOT_AND_DIRECT = "IN_BOT_AND_DIRECT"


@dataclass(frozen=True, slots=True)
class ListingContactPreferences:
    mode: ListingContactMode = ListingContactMode.IN_BOT_ONLY
    share_telegram_username: bool = False
    share_phone: bool = False
    share_email: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.mode, ListingContactMode):
            raise ListingValidationError("A supported contact mode is required")
        flags = (self.share_telegram_username, self.share_phone, self.share_email)
        if any(type(flag) is not bool for flag in flags):
            raise ListingValidationError("Contact sharing flags must be booleans")
        if any(flags) != (self.mode is ListingContactMode.IN_BOT_AND_DIRECT):
            raise ListingValidationError("Contact mode and sharing flags must agree")


def _normalize_text(
    raw: str, *, name: str, minimum: int, maximum: int, multiline: bool = False
) -> str:
    if not isinstance(raw, str):
        raise ListingValidationError(f"Listing {name} must be a string")
    if multiline:
        raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    allowed_controls = "\n\t" if multiline else ""
    if any(
        category(char) in {"Cc", "Zl", "Zp", "Cs"} and char not in allowed_controls
        for char in raw
    ):
        raise ListingValidationError(f"Listing {name} contains a forbidden character")
    value = raw.strip()
    if not minimum <= len(value) <= maximum:
        raise ListingValidationError(
            f"Listing {name} must have {minimum} to {maximum} characters"
        )
    return value


def normalize_title(raw: str) -> str:
    return _normalize_text(raw, name="title", minimum=3, maximum=120)


def normalize_description(raw: str) -> str:
    return _normalize_text(
        raw, name="description", minimum=10, maximum=4000, multiline=True
    )


def normalize_rental_terms(raw: str) -> str:
    return _normalize_text(
        raw, name="rental terms", minimum=1, maximum=2000, multiline=True
    )


def normalize_photos(raw: Collection[str]) -> tuple[str, ...]:
    if not isinstance(raw, Collection) or isinstance(raw, (str, bytes)):
        raise ListingValidationError("A collection of listing photo IDs is required")
    photos = tuple(raw)
    if len(photos) > 10:
        raise ListingValidationError("A listing may have at most 10 photos")
    for photo in photos:
        if (
            not isinstance(photo, str)
            or not 1 <= len(photo) <= 256
            or not all(33 <= ord(char) <= 126 for char in photo)
        ):
            raise ListingValidationError("Listing photo ID is invalid")
    if len(set(photos)) != len(photos):
        raise ListingValidationError("Listing photo IDs must be unique")
    return photos


def require_listing_utc(timestamp: datetime) -> None:
    if not isinstance(timestamp, datetime) or timestamp.tzinfo is not UTC:
        raise ListingValidationError("Listing timestamps must use UTC")


@dataclass(frozen=True, slots=True)
class ModerationDecisionId:
    value: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.value, UUID):
            raise ListingValidationError("Moderation decision ID must be a UUID")


class ListingRejectionReasonCode(Enum):
    INCOMPLETE_OR_UNCLEAR = "INCOMPLETE_OR_UNCLEAR"
    PROHIBITED_ITEM = "PROHIBITED_ITEM"
    MISLEADING_OR_DUPLICATE = "MISLEADING_OR_DUPLICATE"
    INVALID_PRICE_OR_LOCATION = "INVALID_PRICE_OR_LOCATION"
    POLICY_VIOLATION = "POLICY_VIOLATION"
    OTHER = "OTHER"


@dataclass(frozen=True, slots=True)
class SubmissionId:
    value: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.value, UUID):
            raise ListingValidationError("Submission ID must be a UUID")


class ModerationDecisionOutcome(Enum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


@dataclass(frozen=True, slots=True)
class ModerationDecisionRecord:
    decision_id: ModerationDecisionId
    submission_id: SubmissionId
    listing_id: ListingId
    content_version: int
    moderator_user_id: UserId
    outcome: ModerationDecisionOutcome
    decided_at: datetime
    reason_code: ListingRejectionReasonCode | None = None
    reason_text: str | None = None
    internal_note: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.decision_id, ModerationDecisionId)
            or not isinstance(self.submission_id, SubmissionId)
            or not isinstance(self.listing_id, ListingId)
            or not isinstance(self.moderator_user_id, UserId)
        ):
            raise ListingValidationError("Validated moderation IDs are required")
        if type(self.content_version) is not int or self.content_version < 1:
            raise ListingValidationError("Content version must be a positive integer")
        require_listing_utc(self.decided_at)
        code, text = self.reason_code, self.reason_text
        if self.outcome is ModerationDecisionOutcome.APPROVED:
            if code is not None or text is not None:
                raise ListingValidationError("Approval cannot carry a rejection reason")
        elif self.outcome is ModerationDecisionOutcome.REJECTED:
            if not isinstance(code, ListingRejectionReasonCode) or text is None:
                raise ListingValidationError("Rejection requires code and text")
            reason = _normalize_text(text, name="reason", minimum=3, maximum=500)
            object.__setattr__(self, "reason_text", reason)
        else:
            raise ListingValidationError("Invalid moderation decision outcome")
        if self.internal_note is not None:
            note = _normalize_text(
                self.internal_note, name="note", minimum=1, maximum=1000, multiline=True
            )
            object.__setattr__(self, "internal_note", note)
