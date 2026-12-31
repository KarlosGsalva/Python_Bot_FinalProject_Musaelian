"""Pre-I/O structural checks for initial inquiry admission."""

from dataclasses import FrozenInstanceError, replace
from typing import cast
from uuid import UUID

import pytest

from marketplace.identity.domain.values import (
    ActorMismatchError,
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.inquiries.application.initial_inquiry_inputs import (
    InitialInquiryInput,
    validate_input,
)
from marketplace.inquiries.domain.initial_inquiry import (
    InquiryMessageText,
    InquirySubmissionKey,
    InquiryValidationError,
)
from marketplace.listings.domain.values import ListingId

ACTOR = TrustedTelegramIdentity(TelegramUserId(22), "PrivateUser")
LISTING = ListingId(UUID(int=81))
KEY = InquirySubmissionKey("sensitive-key")


def command() -> InitialInquiryInput:
    return InitialInquiryInput.from_raw(
        actor=ACTOR,
        listing_id=LISTING,
        text=" hello\r\nworld ",
        submission_key=KEY,
        claimed_recipient_id=UserId(UUID(int=3)),
        correlation_id="private-trace",
    )


def test_factory_delegates_normalization_and_hides_payload() -> None:
    c = command()
    assert c.text == InquiryMessageText("hello\nworld")
    assert c.submission_key is KEY
    assert (
        "hello" not in repr(c)
        and "private-trace" not in repr(c)
        and "PrivateUser" not in repr(c)
    )
    with pytest.raises(FrozenInstanceError):
        c.text = c.text  # ty: ignore[invalid-assignment] -- checking frozen input at runtime


@pytest.mark.parametrize(
    "field",
    [
        "actor",
        "listing_id",
        "text",
        "submission_key",
        "claimed_recipient_id",
        "correlation_id",
    ],
)
def test_wrong_types_rejected_at_construction_and_revalidation(field: str) -> None:
    c = command()
    with pytest.raises(InquiryValidationError):
        replace(c, **{field: cast(object, 3.14)})
    object.__setattr__(c, field, object())
    with pytest.raises(InquiryValidationError):
        validate_input(c)


@pytest.mark.parametrize(
    "field", ["actor", "listing_id", "text", "submission_key", "claimed_recipient_id"]
)
def test_uninitialized_nested_wrappers_rejected(field: str) -> None:
    c = command()
    original = getattr(c, field)
    object.__setattr__(c, field, object.__new__(type(original)))
    with pytest.raises(InquiryValidationError):
        validate_input(c)


@pytest.mark.parametrize("raw", [" ", "x" * 1001, "x\x00y", "x\u2028y"])
def test_bad_raw_text(raw: str) -> None:
    with pytest.raises(InquiryValidationError):
        InitialInquiryInput.from_raw(
            actor=ACTOR, listing_id=LISTING, text=raw, submission_key=KEY
        )


@pytest.mark.parametrize("claim", [True, -1, 21])
def test_conflicting_claim_is_rejected(claim: int) -> None:
    with pytest.raises(ActorMismatchError):
        replace(command(), claimed_telegram_user_id=claim)


@pytest.mark.parametrize("recipient", [False, True])
def test_uninitialized_uuid_payload_is_not_a_valid_wrapper(recipient: bool) -> None:
    c = command()
    obj = UserId(object.__new__(UUID)) if recipient else ListingId(object.__new__(UUID))
    object.__setattr__(c, "claimed_recipient_id" if recipient else "listing_id", obj)
    with pytest.raises(InquiryValidationError):
        validate_input(c)


@pytest.mark.parametrize("value", [True, 0, -1])
def test_nested_trusted_id_is_strict(value: object) -> None:
    tg = TelegramUserId(22)
    object.__setattr__(tg, "value", value)
    with pytest.raises(InquiryValidationError):
        replace(command(), actor=TrustedTelegramIdentity(tg))
