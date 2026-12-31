"""Private, structural inputs for preliminary initial-inquiry admission."""

from dataclasses import dataclass
from typing import Never
from uuid import UUID

from marketplace.identity.domain import values as idv
from marketplace.inquiries.domain.initial_inquiry import (
    InquiryMessageText,
    InquirySubmissionKey,
    InquiryValidationError,
    validate_correlation_id,
)
from marketplace.listings.domain.values import ListingId


def raise_clean(error: Exception) -> Never:
    """Drop even an implicit exception context when crossing this boundary."""
    try:
        raise error from None
    except Exception as safe:
        safe.__context__ = None
        raise


def valid_uuid(value: UUID) -> bool:
    # Even an exact UUID instance can be incompletely restored.
    return (
        type(value) is UUID and type(value.int) is int and 0 <= value.int < (1 << 128)
    )


def valid_actor(actor: idv.TrustedTelegramIdentity) -> bool:
    if type(actor) is not idv.TrustedTelegramIdentity:
        return False
    tg = actor.telegram_user_id
    if type(tg) is not idv.TelegramUserId or type(tg.value) is not int or tg.value <= 0:
        return False
    name = actor.telegram_username
    return name is None or (
        type(name) is str
        and idv.TrustedTelegramIdentity(tg, name).telegram_username == name
    )


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class InitialInquiryInput:
    actor: idv.TrustedTelegramIdentity
    listing_id: ListingId
    text: InquiryMessageText
    submission_key: InquirySubmissionKey
    claimed_telegram_user_id: int | None = None
    claimed_recipient_id: idv.UserId | None = None
    correlation_id: str | None = None

    def __post_init__(self) -> None:
        validate_input(self)

    @classmethod
    def from_raw(
        cls,
        *,
        actor: idv.TrustedTelegramIdentity,
        listing_id: ListingId,
        text: str,
        submission_key: InquirySubmissionKey,
        claimed_telegram_user_id: int | None = None,
        claimed_recipient_id: idv.UserId | None = None,
        correlation_id: str | None = None,
    ) -> InitialInquiryInput:
        return cls(
            actor=actor,
            listing_id=listing_id,
            text=InquiryMessageText.from_raw(text),
            submission_key=submission_key,
            claimed_telegram_user_id=claimed_telegram_user_id,
            claimed_recipient_id=claimed_recipient_id,
            correlation_id=correlation_id,
        )


def _valid_shape(command: InitialInquiryInput) -> bool:
    if type(command) is not InitialInquiryInput or not valid_actor(command.actor):
        return False
    recipient = command.claimed_recipient_id
    if (
        type(command.listing_id) is not ListingId
        or not valid_uuid(command.listing_id.value)
        or (
            recipient is not None
            and (type(recipient) is not idv.UserId or not valid_uuid(recipient.value))
        )
        or type(command.text) is not InquiryMessageText
        or type(command.submission_key) is not InquirySubmissionKey
    ):
        return False
    InquiryMessageText(command.text.value)
    InquirySubmissionKey(command.submission_key.value)
    validate_correlation_id(command.correlation_id)
    return True


def validate_input(command: InitialInquiryInput) -> None:
    try:
        if _valid_shape(command):
            claim = command.claimed_telegram_user_id
            if claim is not None:
                command.actor.assert_actor_id(claim)
            return
    except idv.ActorMismatchError:
        raise_clean(idv.ActorMismatchError("Claimed actor mismatch"))
    except Exception:
        pass
    raise_clean(InquiryValidationError("Invalid initial inquiry input"))
