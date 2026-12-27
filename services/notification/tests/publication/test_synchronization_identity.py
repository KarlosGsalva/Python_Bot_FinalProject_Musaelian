"""Canonical identity boundaries for publication synchronization."""

import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import cast
from uuid import UUID, SafeUUID

import pytest

from notification.publication.domain import association as a
from notification.publication.domain.values import (
    PublicationListingId,
    PublicationValidationError,
)

OP = UUID(int=1)
STEP = UUID(int=2)
NOW = datetime(2026, 1, 1, tzinfo=UTC)


class SpoofInt(int):
    pass


class SpoofUUID(UUID):
    pass


@pytest.mark.parametrize("cls", ["PublicationOperationId", "PublicationStepId"])
@pytest.mark.parametrize("number", [0, 1, 2**128 - 1])
def test_valid_uuid_bounds(cls: str, number: int) -> None:
    value = UUID(int=number)
    assert getattr(a, cls)(value).value == value


@pytest.mark.parametrize("cls", ["PublicationOperationId", "PublicationStepId"])
@pytest.mark.parametrize("bad", [None, "uuid", 1, SpoofUUID(int=1)])
def test_uuid_requires_exact_class(cls: str, bad: object) -> None:
    with pytest.raises(PublicationValidationError):
        getattr(a, cls)(bad)


@pytest.mark.parametrize("cls", ["PublicationOperationId", "PublicationStepId"])
@pytest.mark.parametrize(
    "number,safety",
    [
        (-1, SafeUUID.safe),
        (2**128, SafeUUID.unknown),
        (True, SafeUUID.unsafe),
        (SpoofInt(4), SafeUUID.safe),
        (1, "safe"),
        (None, None),
    ],
)
def test_validate_uuid_internals(cls: str, number: int, safety: object) -> None:
    value = object.__new__(UUID)
    if number is not None:
        object.__setattr__(value, "int", number)
        object.__setattr__(value, "is_safe", safety)
    with pytest.raises(PublicationValidationError):
        getattr(a, cls)(value)


@pytest.mark.parametrize(
    "cls,acceptable",
    [
        ("TelegramChatId", [-(2**63), -1, 1, 2**63 - 1]),
        ("TelegramChannelMessageId", [1, 2**63 - 1]),
    ],
)
def test_integer_bounds(cls: str, acceptable: list[int]) -> None:
    for number in acceptable:
        assert getattr(a, cls)(number).value == number


@pytest.mark.parametrize("cls", ["TelegramChatId", "TelegramChannelMessageId"])
@pytest.mark.parametrize(
    "bad", [0, 2**63, -(2**63) - 1, True, False, 2.0, "4", SpoofInt(5)]
)
def test_invalid_telegram_id(cls: str, bad: object) -> None:
    with pytest.raises(PublicationValidationError):
        getattr(a, cls)(bad)


def test_negative_message() -> None:
    with pytest.raises(PublicationValidationError):
        a.TelegramChannelMessageId(-1)


def identities() -> tuple[
    a.ChannelPostIdentity, a.DiscussionThreadIdentity, a.StatusCommentIdentity
]:
    channel, discussion = a.TelegramChatId(-100), a.TelegramChatId(-200)
    post = a.ChannelPostIdentity(channel, a.TelegramChannelMessageId(31))
    thread = a.DiscussionThreadIdentity(
        post, discussion, a.TelegramChannelMessageId(32)
    )
    return post, thread, a.StatusCommentIdentity(thread, a.TelegramChannelMessageId(33))


def test_associations() -> None:
    post, thread, comment = identities()
    assert (
        a.TrustedPublicationDestination(
            post.channel_chat, thread.discussion_chat
        ).channel_chat
        == post.channel_chat
    )
    assert a.TrustedPublicationDestination(post.channel_chat).discussion_chat is None
    with pytest.raises(PublicationValidationError):
        a.TrustedPublicationDestination(post.channel_chat, post.channel_chat)
    with pytest.raises(PublicationValidationError):
        replace(thread, discussion_chat=post.channel_chat)
    with pytest.raises(PublicationValidationError):
        replace(comment, message_id=thread.root_message_id)
    with pytest.raises(FrozenInstanceError):
        field_name = "message_id"
        setattr(comment, field_name, thread.root_message_id)


@pytest.mark.parametrize("field", ["channel_chat", "message_id"])
def test_post_rejects_mistyped_parts(field: str) -> None:
    post, _, _ = identities()
    with pytest.raises(PublicationValidationError):
        replace(post, **{field: 1})


class BrokenZone(tzinfo):
    def tzname(self, dt: datetime | None) -> str:
        return "broken"

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def utcoffset(self, dt: datetime | None) -> timedelta:
        raise RuntimeError("sensitive provider information")


@pytest.mark.parametrize(
    "when",
    [
        NOW.replace(tzinfo=None),
        NOW.replace(tzinfo=timezone(timedelta(hours=1))),
        NOW.replace(tzinfo=BrokenZone()),
        0,
    ],
)
def test_invalid_timestamp_is_sanitized(when: object) -> None:
    with pytest.raises(PublicationValidationError) as caught:
        a.utc_timestamp(cast(datetime, when))
    assert "sensitive" not in str(caught.value)
    assert caught.value.__context__ is None


def test_timestamp_accepts_zero_offset_and_normalizes() -> None:
    alternate = timezone(timedelta(0), "alternate")
    actual = a.utc_timestamp(NOW.replace(tzinfo=alternate))
    assert actual == NOW and actual.tzinfo is UTC


@pytest.mark.parametrize(
    "kind",
    [
        "CHANNEL_POST_CREATE",
        "CHANNEL_POST_UPDATE",
        "DISCUSSION_STATUS_COMMENT",
        "DISCUSSION_PIN_OPERATION",
    ],
)
@pytest.mark.parametrize(
    "state",
    [
        "PENDING",
        "IN_PROGRESS",
        "ACKNOWLEDGED",
        "RECOVERABLE_FAILURE",
        "UNKNOWN",
        "UNSUPPORTED",
        "PERMANENT_FAILURE",
    ],
)
@pytest.mark.parametrize(
    "evidence", ["none", "post", "comment", "pin", "code", "mixed", "post_and_code"]
)
def test_complete_evidence_matrix(kind: str, state: str, evidence: str) -> None:
    post, _, comment = identities()
    parts = (
        post if evidence in {"post", "post_and_code"} else None,
        comment if evidence in {"comment", "mixed"} else None,
        comment if evidence in {"pin", "mixed"} else None,
        "transport.timeout" if evidence in {"code", "post_and_code"} else None,
    )
    accepted = {
        "CHANNEL_POST_CREATE": "post",
        "CHANNEL_POST_UPDATE": "none",
        "DISCUSSION_STATUS_COMMENT": "comment",
        "DISCUSSION_PIN_OPERATION": "pin",
    }[kind]
    valid = (state == "ACKNOWLEDGED" and evidence == accepted) or (
        state not in {"PENDING", "IN_PROGRESS", "ACKNOWLEDGED"} and evidence == "code"
    )
    args = (a.PublicationStepId(STEP), a.StepKind[kind], 1, a.StepState[state], NOW)
    if valid:
        assert a.StepOutcomeRecord(*args, *parts).recorded_at == NOW
    else:
        with pytest.raises(PublicationValidationError):
            a.StepOutcomeRecord(*args, *parts)


@pytest.mark.parametrize(
    "field,bad",
    [
        ("step_id", STEP),
        ("step_kind", "channel_post_update"),
        ("attempt_number", 0),
        ("attempt_number", -1),
        ("attempt_number", True),
        ("outcome", "unknown"),
        ("recorded_at", NOW.replace(tzinfo=None)),
        ("error_code", ""),
        ("error_code", 4),
        ("error_code", "sensitive: provider body"),
        ("error_code", "a" * 65),
    ],
)
def test_bad_attempt_values(field: str, bad: object) -> None:
    record = a.StepOutcomeRecord(
        a.PublicationStepId(STEP),
        a.StepKind.CHANNEL_POST_UPDATE,
        1,
        a.StepState.UNKNOWN,
        NOW,
        error_code="timeout",
    )
    with pytest.raises(PublicationValidationError):
        replace(record, **{field: bad})


@pytest.mark.parametrize(
    "field,bad",
    [
        ("operation_id", OP),
        ("step_id", STEP),
        ("step_kind", "unknown"),
        ("recorded_at", NOW.replace(tzinfo=None)),
        ("reason_code", "free text!"),
    ],
)
def test_limitation_has_only_bound_evidence(field: str, bad: object) -> None:
    known = a.CapabilityLimitation(
        a.PublicationOperationId(OP),
        a.PublicationStepId(STEP),
        a.StepKind.CHANNEL_POST_UPDATE,
        NOW,
        "not_supported",
    )
    with pytest.raises(PublicationValidationError):
        replace(known, **{field: bad})


def test_only_stdlib_and_notification_modules_are_loaded() -> None:
    probe = """
import sys
import notification.publication.domain.association
import notification.publication.domain.operations
unexpected = {name.partition('.')[0] for name in sys.modules} - sys.stdlib_module_names - {'notification', '__main__'}
assert not unexpected, unexpected
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", probe], check=True)


@pytest.mark.parametrize("cls", [a.PublicationOperationId, a.PublicationStepId])
def test_distinct_semantic_id_is_not_a_listing_id(
    cls: type[a.PublicationOperationId] | type[a.PublicationStepId],
) -> None:
    assert not isinstance(cls(OP), PublicationListingId)


class NoncanonicalDate(datetime):
    pass


def test_rejects_datetime_subclass() -> None:
    with pytest.raises(PublicationValidationError):
        a.utc_timestamp(NoncanonicalDate(2026, 12, 1, tzinfo=UTC))


@pytest.mark.parametrize(
    "level,field",
    [
        ("destination", "channel_chat"),
        ("destination", "discussion_chat"),
        ("thread", "channel_post"),
        ("thread", "discussion_chat"),
        ("thread", "root_message_id"),
        ("comment", "thread"),
        ("comment", "message_id"),
    ],
)
def test_exact_nested_associations(level: str, field: str) -> None:
    post, thread, comment = identities()
    subject = {
        "destination": a.TrustedPublicationDestination(post.channel_chat),
        "thread": thread,
        "comment": comment,
    }[level]
    with pytest.raises(PublicationValidationError):
        replace(subject, **{field: object()})
