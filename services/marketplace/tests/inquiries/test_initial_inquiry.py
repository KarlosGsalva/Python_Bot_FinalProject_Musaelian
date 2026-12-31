"""Pure initial inquiry domain tests (INQ-03a; INQ-001/003/006/008/009)."""

import ast
from collections.abc import Callable
from dataclasses import FrozenInstanceError, is_dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from importlib import import_module
from pathlib import Path
from sys import stdlib_module_names
from typing import Protocol, Self, cast
from uuid import UUID

import pytest

from marketplace.discovery.domain.location import CityId, ListingLocation
from marketplace.identity.domain.values import UserId
from marketplace.inquiries.domain.direct_contact import InquiryValidationError
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import ListingAdminActionId, ListingStatus
from marketplace.listings.domain.lifecycle import (
    edit_listing_content,
    republish_listing,
    set_listing_restriction,
    unpublish_listing,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    SubmissionId,
)

SENTINEL_PHONE = "+15550109999"
SENTINEL_EMAIL = "secret.sentinel@example.invalid"
SENTINEL_BODY = f"Private inquiry body {SENTINEL_PHONE} {SENTINEL_EMAIL}"
SENTINEL_KEY = "sub:secret-key-9999"
SENTINEL_CORR = "corr-secret-9999"
NOW = datetime(2026, 2, 10, 12, 0, tzinfo=UTC)
PLUS_ZERO = timezone(timedelta(0))
PLUS_TWO = timezone(timedelta(hours=2))
CONV_UUID = UUID(int=101)
OTHER_CONV_UUID = UUID(int=102)
MSG_UUID = UUID(int=201)
OTHER_MSG_UUID = UUID(int=202)
INTENT_UUID = UUID(int=301)
OTHER_INTENT_UUID = UUID(int=302)
LISTING_ID = ListingId(UUID(int=401))
OTHER_LISTING_ID = ListingId(UUID(int=402))
RENTER_ID = UserId(UUID(int=501))
OWNER_ID = UserId(UUID(int=502))
OTHER_USER_ID = UserId(UUID(int=503))
MODERATOR_ID = UserId(UUID(int=504))
CITY_ID = CityId(UUID(int=601))
AUDIT_ID = ListingAdminActionId(UUID(int=602))
SUBMISSION_ID = SubmissionId(UUID(int=603))


class _StrSubclass(str):
    """Used to confirm exact str checks reject subclasses."""


class _InquiryMessageTextProto(Protocol):
    @property
    def value(self) -> str: ...

    def __init__(self, value: str) -> None: ...

    @classmethod
    def from_raw(cls, raw: str) -> Self: ...


def _load_inquiry_message_text() -> type[_InquiryMessageTextProto]:
    try:
        module = import_module("marketplace.inquiries.domain.initial_inquiry")
    except ModuleNotFoundError as exc:
        pytest.fail(
            f"Missing initial inquiry domain module for Cycle 1 I2.1 behavior: {exc}"
        )
    cls = getattr(module, "InquiryMessageText", None)
    assert isinstance(cls, type), "InquiryMessageText must be defined"
    return cast(type[_InquiryMessageTextProto], cls)


def _assert_sanitized_validation_error(error: InquiryValidationError) -> None:
    assert type(error) is InquiryValidationError
    assert error.__cause__ is None
    assert error.__context__ is None
    for rendered in (str(error), repr(error)):
        assert SENTINEL_BODY not in rendered
        assert SENTINEL_PHONE not in rendered
        assert SENTINEL_EMAIL not in rendered


# ---------------------------------------------------------------------------
# Cycle 1 — I2.1 Text Normalization, Validation & Redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Hello", "Hello"),
        ("  Hello  ", "Hello"),
        ("\n\nHello\n\n", "Hello"),
        ("\r\n  Hello\r\nworld  \r\n", "Hello\nworld"),
        ("Line 1\rLine 2\r\n\r\nLine 3", "Line 1\nLine 2\n\nLine 3"),
        ("\u00a0Привет, мир!\u00a0", "Привет, мир!"),
        (
            "  *bold* <b>tag</b> /start [link](https://example.com)  ",
            "*bold* <b>tag</b> /start [link](https://example.com)",
        ),
    ],
)
def test_text_normalizes_line_endings_trims_edges_and_preserves_internal_newlines(
    raw: str, expected: str
) -> None:
    text_cls = _load_inquiry_message_text()
    normalized = text_cls.from_raw(raw)
    assert type(normalized) is text_cls
    assert normalized.value == expected


@pytest.mark.parametrize(
    ("raw", "expected_len"),
    [
        ("a", 1),
        ("Я", 1),
        ("🛠", 1),
        ("а" * 1000, 1000),
        ("🛠" * 1000, 1000),
        ("a" * 499 + "\n" + "b" * 500, 1000),
        ("  \r\n" + ("a" * 1000) + "\r\n  ", 1000),
        ("a" * 999 + "\r\n", 999),
    ],
)
def test_text_accepts_valid_unicode_code_point_length_boundaries(
    raw: str, expected_len: int
) -> None:
    text_cls = _load_inquiry_message_text()
    normalized = text_cls.from_raw(raw)
    assert len(normalized.value) == expected_len


@pytest.mark.parametrize(
    "too_long",
    [
        "a" * 1001,
        "а" * 1001,
        "🛠" * 1001,
        "a" * 500 + "\n" + "b" * 500,
        "a" * 500 + "\r\n" + "b" * 500,
    ],
)
def test_text_rejects_above_1000_unicode_code_points(too_long: str) -> None:
    text_cls = _load_inquiry_message_text()
    with pytest.raises(InquiryValidationError) as exc:
        text_cls.from_raw(too_long)
    _assert_sanitized_validation_error(exc.value)


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        " ",
        "   \n\n  ",
        "\r\n\r",
        "\u00a0  ",
        None,
        123,
        b"hello",
        ["hello"],
        _StrSubclass("hello"),
    ],
)
def test_text_rejects_empty_whitespace_only_and_invalid_types(
    invalid: object,
) -> None:
    text_cls = _load_inquiry_message_text()
    with pytest.raises(InquiryValidationError) as exc:
        text_cls.from_raw(cast(str, invalid))
    _assert_sanitized_validation_error(exc.value)


@pytest.mark.parametrize(
    "forbidden",
    [
        "hello\x00world",
        "hello\x07world",
        "hello\tworld",
        "hello\x0bworld",
        "hello\x0cworld",
        "hello\x1bworld",
        "hello\x7fworld",
        "hello\u0085world",
        "hello\u2028world",
        "hello\u2029world",
        "hello\ud800world",
        "hello\udfffworld",
        "\thello",
        "hello\t",
        "\x0bhello",
        "hello\x0c",
        "\u0085hello",
        "hello\u0085",
        "\u2028hello",
        "hello\u2029",
    ],
)
def test_text_rejects_forbidden_controls_separators_and_surrogates(
    forbidden: str,
) -> None:
    text_cls = _load_inquiry_message_text()
    with pytest.raises(InquiryValidationError) as exc:
        text_cls.from_raw(forbidden)
    _assert_sanitized_validation_error(exc.value)


def test_message_text_constructor_is_non_coercive_and_frozen() -> None:
    text_cls = _load_inquiry_message_text()
    canonical = text_cls("Hello\nworld")
    assert canonical.value == "Hello\nworld"
    _assert_frozen(canonical, "value", "changed")

    for non_canonical in (
        " hello",
        "hello ",
        "\nhello",
        "hello\n",
        "a\r\nb",
        "a\rb",
        "",
        "   ",
        "a" * 1001,
        "a\tb",
        "a\u2028b",
        "a\ud800b",
        _StrSubclass("hello"),
        None,
        123,
    ):
        with pytest.raises(InquiryValidationError) as exc:
            text_cls(cast(str, non_canonical))
        _assert_sanitized_validation_error(exc.value)


def test_message_text_redacts_body_from_repr_and_errors() -> None:
    text_cls = _load_inquiry_message_text()
    accepted = text_cls.from_raw(SENTINEL_BODY)
    rendered = repr(accepted)
    assert SENTINEL_BODY not in rendered
    assert SENTINEL_PHONE not in rendered
    assert SENTINEL_EMAIL not in rendered

    for raw_bad in (
        f"{SENTINEL_BODY}\t",
        f"{SENTINEL_BODY}\u2028",
        f"{SENTINEL_BODY}" + ("x" * 1000),
    ):
        with pytest.raises(InquiryValidationError) as exc:
            text_cls.from_raw(raw_bad)
        _assert_sanitized_validation_error(exc.value)

    with pytest.raises(InquiryValidationError) as ctor_exc:
        text_cls(f" {SENTINEL_BODY}")
    _assert_sanitized_validation_error(ctor_exc.value)


# ---------------------------------------------------------------------------
# Cycle 2 — Value Objects, Entities, Privacy-Minimized Intent & Invariants
# ---------------------------------------------------------------------------


class _UUIDSubclass(UUID):
    """Used to confirm exact UUID checks reject subclasses."""


class _DatetimeSubclass(datetime):
    """Used to confirm exact datetime checks reject subclasses."""


class _UserIdSubclass(UserId):
    """Used to confirm exact UserId checks reject subclasses."""


class _ListingIdSubclass(ListingId):
    """Used to confirm exact ListingId checks reject subclasses."""


class _ValueProto(Protocol):
    @property
    def value(self) -> object: ...


class _ConversationProto(Protocol):
    @property
    def created_at(self) -> datetime: ...


class _MessageProto(Protocol):
    @property
    def operation_kind(self) -> object: ...

    @property
    def created_at(self) -> datetime: ...


class _IntentProto(Protocol):
    @property
    def occurred_at(self) -> datetime: ...

    @property
    def correlation_id(self) -> str | None: ...


class _AcceptanceProto(Protocol):
    @property
    def created_conversation(self) -> bool: ...


def _corrupt(instance: object, **attributes: object) -> None:
    """Mutate a fresh local immutable test object to simulate corrupted storage."""
    for name, value in attributes.items():
        object.__setattr__(instance, name, value)


def _assert_frozen(instance: object, attribute: str, value: object) -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(instance, attribute, value)


def _assert_sanitized_error(error: InquiryValidationError) -> None:
    _assert_sanitized_validation_error(error)
    for rendered in (str(error), repr(error)):
        assert SENTINEL_KEY not in rendered
        assert SENTINEL_CORR not in rendered


def _load_symbol(name: str) -> object:
    try:
        module = import_module("marketplace.inquiries.domain.initial_inquiry")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Missing initial inquiry domain module for {name}: {exc}")
    symbol = getattr(module, name, None)
    if symbol is None:
        pytest.fail(f"Missing Cycle 2 symbol {name} in initial_inquiry")
    return symbol


def _load_callable(name: str) -> Callable[..., object]:
    symbol = _load_symbol(name)
    assert callable(symbol), f"{name} must be callable"
    return symbol


def _load_type(name: str) -> type[object]:
    symbol = _load_symbol(name)
    assert isinstance(symbol, type), f"{name} must be a type"
    return symbol


def _load_enum_member(enum_name: str, member_name: str) -> object:
    enum_cls = _load_type(enum_name)
    member = getattr(enum_cls, member_name, None)
    if member is None:
        pytest.fail(f"Missing {enum_name}.{member_name}")
    return member


def _make_subclass(base: type[object], label: str) -> Callable[..., object]:
    sub = type(f"_{label}Subclass", (base,), {})
    return cast(Callable[..., object], sub)


def _dataclass_field_names(instance: object) -> set[str]:
    assert is_dataclass(instance)
    field_map = cast(dict[str, object], type(instance).__dict__["__dataclass_fields__"])
    return set(field_map)


def _make_cycle2_bundle(
    *,
    conv_uuid: UUID = CONV_UUID,
    msg_uuid: UUID = MSG_UUID,
    intent_uuid: UUID = INTENT_UUID,
    listing_id: ListingId = LISTING_ID,
    renter_id: UserId = RENTER_ID,
    owner_id: UserId = OWNER_ID,
    conv_at: datetime = NOW,
    msg_at: datetime = NOW,
    intent_at: datetime = NOW,
    body: str = SENTINEL_BODY,
    correlation_id: str | None = "req-1.a_2",
) -> tuple[object, object, object]:
    conv_id = _load_callable("ConversationId")(conv_uuid)
    msg_id = _load_callable("InquiryMessageId")(msg_uuid)
    intent_id = _load_callable("InquiryNotificationIntentId")(intent_uuid)
    text = _load_inquiry_message_text().from_raw(body)
    category = _load_enum_member("InquiryNotificationCategory", "INQUIRY_RECEIVED")
    conv = _load_callable("InquiryConversation")(
        conv_id, listing_id, renter_id, owner_id, conv_at
    )
    msg = _load_callable("InquiryMessage")(
        msg_id, conv_id, listing_id, renter_id, owner_id, text, msg_at
    )
    intent = _load_callable("InquiryNotificationIntent")(
        intent_id,
        category,
        conv_id,
        msg_id,
        listing_id,
        owner_id,
        intent_at,
        correlation_id,
    )
    return conv, msg, intent


@pytest.mark.parametrize(
    "class_name",
    ["ConversationId", "InquiryMessageId", "InquiryNotificationIntentId"],
)
def test_id_value_objects_enforce_exact_uuid_and_immutability(
    class_name: str,
) -> None:
    id_cls = _load_callable(class_name)
    valid = cast(_ValueProto, id_cls(CONV_UUID))
    assert valid.value == CONV_UUID
    assert valid == id_cls(CONV_UUID)
    _assert_frozen(valid, "value", OTHER_CONV_UUID)

    for bad in (str(CONV_UUID), 123, None, b"uuid", _UUIDSubclass(int=999)):
        with pytest.raises(InquiryValidationError) as exc:
            id_cls(bad)
        _assert_sanitized_error(exc.value)


def test_submission_key_enforces_opaque_token_immutability_and_redaction() -> None:
    key_cls = _load_callable("InquirySubmissionKey")
    for raw in ("k", str(CONV_UUID), "tg:1001:update-42.a_1", "a" * 128, SENTINEL_KEY):
        key = cast(_ValueProto, key_cls(raw))
        assert key.value == raw
    secret_key = key_cls(SENTINEL_KEY)
    assert SENTINEL_KEY not in repr(secret_key)
    _assert_frozen(secret_key, "value", "other")

    for bad in (
        "",
        " ",
        f" {SENTINEL_KEY}",
        f"{SENTINEL_KEY} ",
        f"{SENTINEL_KEY} extra",
        f"{SENTINEL_KEY}/path",
        f"{SENTINEL_KEY}?q=1",
        f"{SENTINEL_KEY}\n",
        f"{SENTINEL_KEY}\t",
        "ключ",
        "a" * 129,
        _StrSubclass(SENTINEL_KEY),
        None,
        123,
    ):
        with pytest.raises(InquiryValidationError) as exc:
            key_cls(bad)
        _assert_sanitized_error(exc.value)


def test_correlation_id_and_utc_timestamp_validators() -> None:
    validate_corr = _load_callable("validate_correlation_id")
    require_utc = _load_callable("require_inquiry_utc")

    assert validate_corr(None) is None
    for good in ("a", "req-1.a_2", "Z" * 64):
        assert validate_corr(good) == good
    for bad_corr in (
        "",
        " ",
        f" {SENTINEL_CORR}",
        f"{SENTINEL_CORR} ",
        f"{SENTINEL_CORR}:1",
        f"{SENTINEL_CORR}/1",
        f"{SENTINEL_CORR}\n",
        "корр",
        "a" * 65,
        _StrSubclass(SENTINEL_CORR),
        123,
    ):
        with pytest.raises(InquiryValidationError) as exc:
            validate_corr(bad_corr)
        _assert_sanitized_error(exc.value)

    assert require_utc(NOW, "accepted_at") == NOW
    normalized = cast(
        datetime, require_utc(datetime(2026, 2, 10, 12, 0, tzinfo=PLUS_ZERO), "ts")
    )
    assert normalized == NOW
    assert normalized.tzinfo is UTC
    for bad_ts in (
        datetime(2026, 2, 10, 12, 0),
        datetime(2026, 2, 10, 14, 0, tzinfo=PLUS_TWO),
        _DatetimeSubclass(2026, 2, 10, 12, 0, tzinfo=UTC),
        date(2026, 2, 10),
        "2026-02-10T12:00:00Z",
        123,
        None,
    ):
        with pytest.raises(InquiryValidationError) as exc:
            require_utc(bad_ts, "ts")
        _assert_sanitized_error(exc.value)


def test_inquiry_enums_match_approved_operation_and_notification_categories() -> None:
    op_enum = cast(type[Enum], _load_type("InquiryOperationKind"))
    cat_enum = cast(type[Enum], _load_type("InquiryNotificationCategory"))
    assert {m.name: m.value for m in op_enum} == {"NEW_INQUIRY": "NEW_INQUIRY"}
    assert {m.name: m.value for m in cat_enum} == {
        "INQUIRY_RECEIVED": "INQUIRY_RECEIVED"
    }


def test_conversation_invariants_self_ban_and_corrupted_nested_values() -> None:
    conv_id_type = _load_type("ConversationId")
    conv_id_ctor = _load_callable("ConversationId")
    conv_cls = _load_callable("InquiryConversation")
    conv_id = conv_id_ctor(CONV_UUID)
    plus_zero = datetime(2026, 2, 10, 12, 0, tzinfo=PLUS_ZERO)

    conv = cast(
        _ConversationProto,
        conv_cls(conv_id, LISTING_ID, RENTER_ID, OWNER_ID, plus_zero),
    )
    assert conv.created_at == NOW
    assert conv.created_at.tzinfo is UTC
    _assert_frozen(conv, "owner_user_id", OTHER_USER_ID)

    bad_conv_id = conv_id_ctor(CONV_UUID)
    _corrupt(bad_conv_id, value=_UUIDSubclass(int=1))
    bad_listing = ListingId(UUID(int=401))
    _corrupt(bad_listing, value="not-a-uuid")
    bad_renter = UserId(UUID(int=501))
    _corrupt(bad_renter, value=_UUIDSubclass(int=2))
    bad_owner = UserId(UUID(int=502))
    _corrupt(bad_owner, value=None)
    conv_id_sub = _make_subclass(conv_id_type, "ConversationId")(CONV_UUID)

    invalid_cases: tuple[tuple[object, object, object, object, object], ...] = (
        (conv_id, LISTING_ID, OWNER_ID, OWNER_ID, NOW),
        (CONV_UUID, LISTING_ID, RENTER_ID, OWNER_ID, NOW),
        (conv_id_sub, LISTING_ID, RENTER_ID, OWNER_ID, NOW),
        (bad_conv_id, LISTING_ID, RENTER_ID, OWNER_ID, NOW),
        (conv_id, _ListingIdSubclass(UUID(int=401)), RENTER_ID, OWNER_ID, NOW),
        (conv_id, bad_listing, RENTER_ID, OWNER_ID, NOW),
        (conv_id, LISTING_ID, _UserIdSubclass(UUID(int=501)), OWNER_ID, NOW),
        (conv_id, LISTING_ID, bad_renter, OWNER_ID, NOW),
        (conv_id, LISTING_ID, RENTER_ID, _UserIdSubclass(UUID(int=502)), NOW),
        (conv_id, LISTING_ID, RENTER_ID, bad_owner, NOW),
        (conv_id, LISTING_ID, RENTER_ID, OWNER_ID, datetime(2026, 2, 10, 12, 0)),
        (
            conv_id,
            LISTING_ID,
            RENTER_ID,
            OWNER_ID,
            datetime(2026, 2, 10, 14, 0, tzinfo=PLUS_TWO),
        ),
        (
            conv_id,
            LISTING_ID,
            RENTER_ID,
            OWNER_ID,
            _DatetimeSubclass(2026, 2, 10, 12, 0, tzinfo=UTC),
        ),
    )
    for args in invalid_cases:
        with pytest.raises(InquiryValidationError) as exc:
            conv_cls(*args)
        _assert_sanitized_error(exc.value)


def test_message_invariants_redaction_and_corrupted_nested_values() -> None:
    msg_id_type = _load_type("InquiryMessageId")
    msg_id_ctor = _load_callable("InquiryMessageId")
    conv_id_ctor = _load_callable("ConversationId")
    text_cls = _load_inquiry_message_text()
    new_inq = _load_enum_member("InquiryOperationKind", "NEW_INQUIRY")
    msg_cls = _load_callable("InquiryMessage")

    msg_id = msg_id_ctor(MSG_UUID)
    conv_id = conv_id_ctor(CONV_UUID)
    text = text_cls.from_raw(SENTINEL_BODY)
    plus_zero = datetime(2026, 2, 10, 12, 0, tzinfo=PLUS_ZERO)

    msg = cast(
        _MessageProto,
        msg_cls(msg_id, conv_id, LISTING_ID, RENTER_ID, OWNER_ID, text, plus_zero),
    )
    assert msg.operation_kind is new_inq
    assert msg.created_at == NOW
    assert msg.created_at.tzinfo is UTC
    rendered = repr(msg)
    assert SENTINEL_BODY not in rendered
    assert SENTINEL_PHONE not in rendered
    assert SENTINEL_EMAIL not in rendered
    _assert_frozen(msg, "text", text_cls("Other"))

    bad_msg_id = msg_id_ctor(MSG_UUID)
    _corrupt(bad_msg_id, value="bad")
    bad_text = text_cls("Valid")
    _corrupt(bad_text, value=f" {SENTINEL_BODY}\t")
    bad_text_type = text_cls("Valid")
    _corrupt(bad_text_type, value=123)
    text_sub = _make_subclass(text_cls, "InquiryMessageText")("Valid")
    msg_id_sub = _make_subclass(msg_id_type, "InquiryMessageId")(MSG_UUID)

    invalid_cases: tuple[tuple[object, ...], ...] = (
        (msg_id, conv_id, LISTING_ID, OWNER_ID, OWNER_ID, text, NOW, new_inq),
        (msg_id_sub, conv_id, LISTING_ID, RENTER_ID, OWNER_ID, text, NOW, new_inq),
        (bad_msg_id, conv_id, LISTING_ID, RENTER_ID, OWNER_ID, text, NOW, new_inq),
        (msg_id, CONV_UUID, LISTING_ID, RENTER_ID, OWNER_ID, text, NOW, new_inq),
        (
            msg_id,
            conv_id,
            _ListingIdSubclass(UUID(int=401)),
            RENTER_ID,
            OWNER_ID,
            text,
            NOW,
            new_inq,
        ),
        (msg_id, conv_id, LISTING_ID, RENTER_ID, OWNER_ID, "raw", NOW, new_inq),
        (msg_id, conv_id, LISTING_ID, RENTER_ID, OWNER_ID, text_sub, NOW, new_inq),
        (msg_id, conv_id, LISTING_ID, RENTER_ID, OWNER_ID, bad_text, NOW, new_inq),
        (msg_id, conv_id, LISTING_ID, RENTER_ID, OWNER_ID, bad_text_type, NOW, new_inq),
        (msg_id, conv_id, LISTING_ID, RENTER_ID, OWNER_ID, text, NOW, "NEW_INQUIRY"),
        (msg_id, conv_id, LISTING_ID, RENTER_ID, OWNER_ID, text, NOW, None),
        (
            msg_id,
            conv_id,
            LISTING_ID,
            RENTER_ID,
            OWNER_ID,
            text,
            datetime(2026, 2, 10, 12, 0),
            new_inq,
        ),
    )
    for args in invalid_cases:
        with pytest.raises(InquiryValidationError) as exc:
            msg_cls(*args)
        _assert_sanitized_error(exc.value)


def test_notification_intent_privacy_minimization_and_validation() -> None:
    intent_id_type = _load_type("InquiryNotificationIntentId")
    intent_id_ctor = _load_callable("InquiryNotificationIntentId")
    conv_id_ctor = _load_callable("ConversationId")
    msg_id_ctor = _load_callable("InquiryMessageId")
    received = _load_enum_member("InquiryNotificationCategory", "INQUIRY_RECEIVED")
    intent_cls = _load_callable("InquiryNotificationIntent")

    intent_id = intent_id_ctor(INTENT_UUID)
    conv_id = conv_id_ctor(CONV_UUID)
    msg_id = msg_id_ctor(MSG_UUID)
    plus_zero = datetime(2026, 2, 10, 12, 0, tzinfo=PLUS_ZERO)

    intent = cast(
        _IntentProto,
        intent_cls(
            intent_id, received, conv_id, msg_id, LISTING_ID, OWNER_ID, plus_zero, None
        ),
    )
    assert intent.occurred_at == NOW
    assert intent.occurred_at.tzinfo is UTC
    assert intent.correlation_id is None
    field_names = _dataclass_field_names(intent)
    assert field_names == {
        "intent_id",
        "category",
        "conversation_id",
        "message_id",
        "listing_id",
        "recipient_user_id",
        "occurred_at",
        "correlation_id",
    }
    forbidden_fields = {
        "text",
        "body",
        "message_text",
        "display_name",
        "sender_display_name",
        "title",
        "listing_title",
        "phone",
        "email",
        "telegram_username",
        "telegram_user_id",
        "contacts",
        "sender_user_id",
    }
    assert field_names.isdisjoint(forbidden_fields)
    _assert_frozen(intent, "correlation_id", "mutated")

    correlated = cast(
        _IntentProto,
        intent_cls(
            intent_id, received, conv_id, msg_id, LISTING_ID, OWNER_ID, NOW, "corr-1_a"
        ),
    )
    assert correlated.correlation_id == "corr-1_a"
    assert SENTINEL_BODY not in repr(correlated)

    bad_intent_id = intent_id_ctor(INTENT_UUID)
    _corrupt(bad_intent_id, value=None)
    bad_recipient = UserId(UUID(int=502))
    _corrupt(bad_recipient, value="corrupted")
    intent_id_sub = _make_subclass(intent_id_type, "IntentId")(INTENT_UUID)

    invalid_cases: tuple[tuple[object, ...], ...] = (
        (intent_id_sub, received, conv_id, msg_id, LISTING_ID, OWNER_ID, NOW, None),
        (bad_intent_id, received, conv_id, msg_id, LISTING_ID, OWNER_ID, NOW, None),
        (
            intent_id,
            "INQUIRY_RECEIVED",
            conv_id,
            msg_id,
            LISTING_ID,
            OWNER_ID,
            NOW,
            None,
        ),
        (intent_id, None, conv_id, msg_id, LISTING_ID, OWNER_ID, NOW, None),
        (intent_id, received, CONV_UUID, msg_id, LISTING_ID, OWNER_ID, NOW, None),
        (intent_id, received, conv_id, MSG_UUID, LISTING_ID, OWNER_ID, NOW, None),
        (
            intent_id,
            received,
            conv_id,
            msg_id,
            _ListingIdSubclass(UUID(int=401)),
            OWNER_ID,
            NOW,
            None,
        ),
        (intent_id, received, conv_id, msg_id, LISTING_ID, bad_recipient, NOW, None),
        (
            intent_id,
            received,
            conv_id,
            msg_id,
            LISTING_ID,
            OWNER_ID,
            datetime(2026, 2, 10, 14, 0, tzinfo=PLUS_TWO),
            None,
        ),
        (
            intent_id,
            received,
            conv_id,
            msg_id,
            LISTING_ID,
            OWNER_ID,
            NOW,
            f"{SENTINEL_CORR} bad",
        ),
        (
            intent_id,
            received,
            conv_id,
            msg_id,
            LISTING_ID,
            OWNER_ID,
            NOW,
            _StrSubclass(SENTINEL_CORR),
        ),
    )
    for args in invalid_cases:
        with pytest.raises(InquiryValidationError) as exc:
            intent_cls(*args)
        _assert_sanitized_error(exc.value)


def test_acceptance_bundle_valid_states_immutability_and_redaction() -> None:
    acc_cls = _load_callable("InitialInquiryAcceptance")
    conv, msg, intent = _make_cycle2_bundle()
    created = cast(_AcceptanceProto, acc_cls(conv, msg, intent, True))
    assert created.created_conversation is True
    rendered = repr(created)
    assert SENTINEL_BODY not in rendered
    assert SENTINEL_PHONE not in rendered
    assert SENTINEL_EMAIL not in rendered
    _assert_frozen(created, "created_conversation", False)

    later = NOW + timedelta(minutes=5)
    reused_conv, later_msg, later_intent = _make_cycle2_bundle(
        conv_at=NOW, msg_at=later, intent_at=later
    )
    reused_same = cast(_AcceptanceProto, acc_cls(conv, msg, intent, False))
    reused_later = cast(
        _AcceptanceProto, acc_cls(reused_conv, later_msg, later_intent, False)
    )
    assert reused_same.created_conversation is False
    assert reused_later.created_conversation is False

    for bad_flag in (1, 0, "true", None):
        with pytest.raises(InquiryValidationError) as exc:
            acc_cls(conv, msg, intent, bad_flag)
        _assert_sanitized_error(exc.value)

    conv_type = _load_type("InquiryConversation")
    conv_sub_type = type("_ConvSubclass", (conv_type,), {})
    conv_sub = object.__new__(conv_sub_type)
    _corrupt(
        conv_sub,
        conversation_id=_load_callable("ConversationId")(CONV_UUID),
        listing_id=LISTING_ID,
        renter_user_id=RENTER_ID,
        owner_user_id=OWNER_ID,
        created_at=NOW,
    )
    assert isinstance(conv_sub, conv_type) and type(conv_sub) is not conv_type
    corrupted_conv, corrupted_msg, corrupted_intent = _make_cycle2_bundle()
    _corrupt(corrupted_conv, owner_user_id="corrupted")
    _corrupt(corrupted_msg, text="corrupted")
    _corrupt(corrupted_intent, correlation_id=f"{SENTINEL_CORR} bad")
    for bad_args in (
        (conv_sub, msg, intent, True),
        (corrupted_conv, msg, intent, True),
        (conv, corrupted_msg, intent, True),
        (conv, msg, corrupted_intent, True),
        (conv, msg, object(), True),
    ):
        with pytest.raises(InquiryValidationError) as exc:
            acc_cls(*bad_args)
        _assert_sanitized_error(exc.value)


def test_acceptance_bundle_rejects_cross_entity_mismatches() -> None:
    acc_cls = _load_callable("InitialInquiryAcceptance")
    conv, msg, intent = _make_cycle2_bundle()
    later = NOW + timedelta(minutes=3)
    earlier = NOW - timedelta(minutes=1)

    other_conv, other_msg, other_intent = _make_cycle2_bundle(
        conv_uuid=OTHER_CONV_UUID,
        msg_uuid=OTHER_MSG_UUID,
        listing_id=OTHER_LISTING_ID,
        renter_id=OTHER_USER_ID,
        owner_id=UserId(UUID(int=504)),
        conv_at=later,
        msg_at=later,
        intent_at=later,
    )
    msg_diff_conv = _make_cycle2_bundle(conv_uuid=OTHER_CONV_UUID)[1]
    intent_diff_conv = _make_cycle2_bundle(conv_uuid=OTHER_CONV_UUID)[2]
    msg_diff_listing = _make_cycle2_bundle(listing_id=OTHER_LISTING_ID)[1]
    intent_diff_listing = _make_cycle2_bundle(listing_id=OTHER_LISTING_ID)[2]
    msg_diff_sender = _make_cycle2_bundle(renter_id=OTHER_USER_ID)[1]
    msg_diff_recipient = _make_cycle2_bundle(owner_id=OTHER_USER_ID)[1]
    intent_diff_recipient = _make_cycle2_bundle(owner_id=OTHER_USER_ID)[2]
    intent_diff_msg_id = _make_cycle2_bundle(msg_uuid=OTHER_MSG_UUID)[2]
    intent_diff_time = _make_cycle2_bundle(intent_at=later)[2]
    _, earlier_msg, earlier_intent = _make_cycle2_bundle(
        conv_at=NOW, msg_at=earlier, intent_at=earlier
    )
    _, later_msg, later_intent = _make_cycle2_bundle(
        conv_at=NOW, msg_at=later, intent_at=later
    )

    mismatches: tuple[tuple[object, object, object, bool], ...] = (
        (conv, msg_diff_conv, intent, False),
        (conv, msg, intent_diff_conv, False),
        (conv, msg_diff_listing, intent, False),
        (conv, msg, intent_diff_listing, False),
        (conv, msg_diff_sender, intent, False),
        (conv, msg_diff_recipient, intent, False),
        (conv, msg, intent_diff_recipient, False),
        (conv, msg, intent_diff_msg_id, False),
        (conv, msg, intent_diff_time, False),
        (conv, earlier_msg, earlier_intent, False),
        (conv, later_msg, later_intent, True),
        (other_conv, other_msg, intent, False),
        (conv, other_msg, other_intent, False),
    )
    for bad_args in mismatches:
        with pytest.raises(InquiryValidationError) as exc:
            acc_cls(*bad_args)
        _assert_sanitized_error(exc.value)


# ---------------------------------------------------------------------------
# Cycle 3 — accept_initial_inquiry (P2, LST-005, I2.2, I2.3, I4.1–I4.2, AST)
# ---------------------------------------------------------------------------


class _ListingSubclass(ModerationListing):
    """Used to confirm exact ModerationListing checks reject subclasses."""


class _FullConversationProto(Protocol):
    @property
    def conversation_id(self) -> object: ...

    @property
    def listing_id(self) -> ListingId: ...

    @property
    def renter_user_id(self) -> UserId: ...

    @property
    def owner_user_id(self) -> UserId: ...

    @property
    def created_at(self) -> datetime: ...


class _FullMessageProto(Protocol):
    @property
    def message_id(self) -> object: ...

    @property
    def conversation_id(self) -> object: ...

    @property
    def listing_id(self) -> ListingId: ...

    @property
    def sender_user_id(self) -> UserId: ...

    @property
    def recipient_user_id(self) -> UserId: ...

    @property
    def text(self) -> _InquiryMessageTextProto: ...

    @property
    def created_at(self) -> datetime: ...

    @property
    def operation_kind(self) -> object: ...


class _FullIntentProto(Protocol):
    @property
    def intent_id(self) -> object: ...

    @property
    def category(self) -> object: ...

    @property
    def conversation_id(self) -> object: ...

    @property
    def message_id(self) -> object: ...

    @property
    def listing_id(self) -> ListingId: ...

    @property
    def recipient_user_id(self) -> UserId: ...

    @property
    def occurred_at(self) -> datetime: ...

    @property
    def correlation_id(self) -> str | None: ...


class _FullAcceptanceProto(Protocol):
    @property
    def conversation(self) -> _FullConversationProto: ...

    @property
    def message(self) -> _FullMessageProto: ...

    @property
    def notification_intent(self) -> _FullIntentProto: ...

    @property
    def created_conversation(self) -> bool: ...


def _load_error_type(name: str) -> type[Exception]:
    symbol = _load_type(name)
    assert issubclass(symbol, Exception), f"{name} must be an Exception subclass"
    return symbol


def _assert_sanitized_domain_error(
    error: BaseException, *, expected_type: type[Exception]
) -> None:
    assert type(error) is expected_type
    assert not isinstance(error, PermissionError)
    assert error.__cause__ is None
    assert error.__context__ is None
    for rendered in (str(error), repr(error)):
        assert SENTINEL_BODY not in rendered
        assert SENTINEL_PHONE not in rendered
        assert SENTINEL_EMAIL not in rendered
        assert SENTINEL_KEY not in rendered
        assert SENTINEL_CORR not in rendered
        assert str(OWNER_ID.value) not in rendered


def _make_listing(
    *,
    listing_id: ListingId = LISTING_ID,
    owner_user_id: UserId = OWNER_ID,
    contact_mode: ListingContactMode = ListingContactMode.IN_BOT_ONLY,
    status: ListingStatus = ListingStatus.APPROVED,
    content_version: int = 1,
    approved_content_version: int | None = 1,
    is_active: bool = True,
    is_restricted: bool = False,
    active_submission_id: SubmissionId | None = None,
) -> ModerationListing:
    prefs = (
        ListingContactPreferences(
            ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
        )
        if contact_mode is ListingContactMode.IN_BOT_AND_DIRECT
        else ListingContactPreferences()
    )
    draft = ListingDraft(
        listing_id=listing_id,
        owner_user_id=owner_user_id,
        title="Cordless drill",
        created_at=NOW,
        updated_at=NOW,
        description="Reliable brushless drill with two batteries.",
        rental_terms="Return clean with charger.",
        category=ListingCategory.TOOLS,
        price=RentalPrice(Decimal("900.00"), Currency.RUB, RentalPeriodUnit.DAY),
        location=ListingLocation(CITY_ID),
        contact_preferences=prefs,
        photos=("opaque-photo-1",),
    )
    return ModerationListing(
        draft=draft,
        status=status,
        content_version=content_version,
        approved_content_version=approved_content_version,
        is_active=is_active,
        is_restricted=is_restricted,
        active_submission_id=active_submission_id,
    )


def _accept_defaults(**overrides: object) -> dict[str, object]:
    params: dict[str, object] = {
        "requested_listing_id": LISTING_ID,
        "listing": _make_listing(),
        "sender_user_id": RENTER_ID,
        "text": _load_inquiry_message_text().from_raw(SENTINEL_BODY),
        "existing_conversation": None,
        "conversation_id": _load_callable("ConversationId")(CONV_UUID),
        "message_id": _load_callable("InquiryMessageId")(MSG_UUID),
        "intent_id": _load_callable("InquiryNotificationIntentId")(INTENT_UUID),
        "accepted_at": NOW,
        "claimed_recipient_user_id": None,
        "correlation_id": "req-1.a_2",
    }
    params.update(overrides)
    return params


def test_accept_initial_inquiry_first_submission_and_in_bot_only_listing() -> None:
    accept = _load_callable("accept_initial_inquiry")
    new_inq = _load_enum_member("InquiryOperationKind", "NEW_INQUIRY")
    received = _load_enum_member("InquiryNotificationCategory", "INQUIRY_RECEIVED")
    plus_zero = datetime(2026, 2, 10, 12, 0, tzinfo=PLUS_ZERO)

    first = cast(
        _FullAcceptanceProto,
        accept(
            **_accept_defaults(
                listing=_make_listing(contact_mode=ListingContactMode.IN_BOT_ONLY),
                accepted_at=plus_zero,
                claimed_recipient_user_id=None,
                correlation_id="corr-first_1",
            )
        ),
    )
    assert first.created_conversation is True
    assert first.conversation.conversation_id == _load_callable("ConversationId")(
        CONV_UUID
    )
    assert first.conversation.listing_id == LISTING_ID
    assert first.conversation.renter_user_id == RENTER_ID
    assert first.conversation.owner_user_id == OWNER_ID
    assert first.conversation.created_at == NOW
    assert first.conversation.created_at.tzinfo is UTC
    assert first.message.message_id == _load_callable("InquiryMessageId")(MSG_UUID)
    assert first.message.conversation_id == first.conversation.conversation_id
    assert first.message.sender_user_id == RENTER_ID
    assert first.message.recipient_user_id == OWNER_ID
    assert first.message.text.value == SENTINEL_BODY
    assert first.message.operation_kind is new_inq
    assert first.notification_intent.intent_id == _load_callable(
        "InquiryNotificationIntentId"
    )(INTENT_UUID)
    assert first.notification_intent.category is received
    assert (
        first.notification_intent.conversation_id == first.conversation.conversation_id
    )
    assert first.notification_intent.message_id == first.message.message_id
    assert first.notification_intent.listing_id == LISTING_ID
    assert first.notification_intent.recipient_user_id == OWNER_ID
    assert first.notification_intent.occurred_at == NOW
    assert first.notification_intent.correlation_id == "corr-first_1"
    assert SENTINEL_BODY not in repr(first.notification_intent)

    matched_direct = cast(
        _FullAcceptanceProto,
        accept(
            **_accept_defaults(
                listing=_make_listing(
                    contact_mode=ListingContactMode.IN_BOT_AND_DIRECT
                ),
                claimed_recipient_user_id=OWNER_ID,
                correlation_id=None,
            )
        ),
    )
    assert matched_direct.message.recipient_user_id == OWNER_ID
    assert matched_direct.notification_intent.correlation_id is None


def test_accept_reuses_canonical_conversation_without_overwriting_id() -> None:
    accept = _load_callable("accept_initial_inquiry")
    first = cast(_FullAcceptanceProto, accept(**_accept_defaults()))
    later = NOW + timedelta(minutes=5)

    # Deliberate repeated submission with identical text and a different candidate ID
    # must reuse the authoritative existing conversation ID and create new records.
    repeated = cast(
        _FullAcceptanceProto,
        accept(
            **_accept_defaults(
                existing_conversation=first.conversation,
                conversation_id=_load_callable("ConversationId")(OTHER_CONV_UUID),
                message_id=_load_callable("InquiryMessageId")(OTHER_MSG_UUID),
                intent_id=_load_callable("InquiryNotificationIntentId")(
                    OTHER_INTENT_UUID
                ),
                accepted_at=later,
                correlation_id="corr-second_2",
            )
        ),
    )
    assert repeated.created_conversation is False
    assert repeated.conversation == first.conversation
    assert repeated.conversation.conversation_id == first.conversation.conversation_id
    assert repeated.message.conversation_id == first.conversation.conversation_id
    assert (
        repeated.notification_intent.conversation_id
        == first.conversation.conversation_id
    )
    assert repeated.message.message_id != first.message.message_id
    assert repeated.notification_intent.intent_id != first.notification_intent.intent_id
    assert repeated.message.text == first.message.text
    assert repeated.message.created_at == later
    assert repeated.notification_intent.occurred_at == later

    # Equal timestamp on reuse is permitted.
    equal_ts = cast(
        _FullAcceptanceProto,
        accept(
            **_accept_defaults(
                existing_conversation=first.conversation,
                conversation_id=_load_callable("ConversationId")(OTHER_CONV_UUID),
                message_id=_load_callable("InquiryMessageId")(OTHER_MSG_UUID),
                intent_id=_load_callable("InquiryNotificationIntentId")(
                    OTHER_INTENT_UUID
                ),
                accepted_at=NOW,
            )
        ),
    )
    assert equal_ts.created_conversation is False
    assert equal_ts.conversation.conversation_id == first.conversation.conversation_id

    # Fresh LST-005 revalidation still rejects repeated inquiry on unpublished listing.
    unavailable_err = _load_error_type("InquiryListingUnavailableError")
    unpublished, _, _ = unpublish_listing(
        _make_listing(), unpublished_at=NOW + timedelta(minutes=1)
    )
    with pytest.raises(unavailable_err) as exc:
        accept(
            **_accept_defaults(
                listing=unpublished,
                existing_conversation=first.conversation,
                accepted_at=later,
            )
        )
    _assert_sanitized_domain_error(exc.value, expected_type=unavailable_err)


def _ineligible_listings() -> list[tuple[str, ModerationListing | None]]:
    base = _make_listing()
    unpublished, _, _ = unpublish_listing(
        base, unpublished_at=NOW + timedelta(minutes=1)
    )
    material_edited, _, _ = edit_listing_content(
        base, updated_at=NOW + timedelta(minutes=1), title="Changed drill model"
    )
    restricted, _, _ = set_listing_restriction(
        base,
        restricted=True,
        audit_id=AUDIT_ID,
        moderator_user_id=MODERATOR_ID,
        reason="Safety hold",
        recorded_at=NOW + timedelta(minutes=1),
    )
    return [
        ("missing_deleted", None),
        ("unpublished_inactive", unpublished),
        (
            "draft",
            _make_listing(
                status=ListingStatus.DRAFT,
                approved_content_version=None,
                is_active=False,
            ),
        ),
        (
            "pending_moderation",
            _make_listing(
                status=ListingStatus.PENDING_MODERATION,
                approved_content_version=None,
                is_active=False,
                active_submission_id=SUBMISSION_ID,
            ),
        ),
        (
            "rejected",
            _make_listing(
                status=ListingStatus.REJECTED,
                approved_content_version=None,
                is_active=False,
            ),
        ),
        ("material_edit_invalidated", material_edited),
        (
            "stale_approval_version",
            _make_listing(
                status=ListingStatus.APPROVED,
                content_version=2,
                approved_content_version=1,
                is_active=True,
            ),
        ),
        ("restricted", restricted),
    ]


@pytest.mark.parametrize(
    ("label", "target_listing"),
    _ineligible_listings(),
    ids=[item[0] for item in _ineligible_listings()],
)
def test_accept_initial_inquiry_rejects_missing_and_all_lst005_ineligible_states(
    label: str, target_listing: ModerationListing | None
) -> None:
    assert label
    accept = _load_callable("accept_initial_inquiry")
    unavailable_err = _load_error_type("InquiryListingUnavailableError")
    assert issubclass(unavailable_err, RuntimeError)

    # Eligibility check must precede self-inquiry and claimed-recipient checks
    # so missing/ineligible listings never act as an owner-ID oracle.
    for overrides in (
        {"listing": target_listing},
        {"listing": target_listing, "claimed_recipient_user_id": OTHER_USER_ID},
        {"listing": target_listing, "sender_user_id": OWNER_ID},
    ):
        with pytest.raises(unavailable_err) as exc:
            accept(**_accept_defaults(**overrides))
        _assert_sanitized_domain_error(exc.value, expected_type=unavailable_err)


def test_accept_republication_and_restriction_lift_reenable_contact() -> None:
    accept = _load_callable("accept_initial_inquiry")
    unavailable_err = _load_error_type("InquiryListingUnavailableError")

    base = _make_listing()
    unpublished, _, _ = unpublish_listing(
        base, unpublished_at=NOW + timedelta(minutes=1)
    )
    with pytest.raises(unavailable_err):
        accept(**_accept_defaults(listing=unpublished))

    republished, _ = republish_listing(
        unpublished, republished_at=NOW + timedelta(minutes=2)
    )
    accepted_repub = cast(
        _FullAcceptanceProto,
        accept(
            **_accept_defaults(
                listing=republished, accepted_at=NOW + timedelta(minutes=3)
            )
        ),
    )
    assert accepted_repub.created_conversation is True

    restricted, _, _ = set_listing_restriction(
        republished,
        restricted=True,
        audit_id=AUDIT_ID,
        moderator_user_id=MODERATOR_ID,
        reason="Temporary hold",
        recorded_at=NOW + timedelta(minutes=4),
    )
    with pytest.raises(unavailable_err):
        accept(
            **_accept_defaults(
                listing=restricted, accepted_at=NOW + timedelta(minutes=5)
            )
        )

    lifted, _, _ = set_listing_restriction(
        restricted,
        restricted=False,
        audit_id=ListingAdminActionId(UUID(int=604)),
        moderator_user_id=MODERATOR_ID,
        reason="Resolved",
        recorded_at=NOW + timedelta(minutes=6),
    )
    accepted_lifted = cast(
        _FullAcceptanceProto,
        accept(
            **_accept_defaults(listing=lifted, accepted_at=NOW + timedelta(minutes=7))
        ),
    )
    assert accepted_lifted.message.recipient_user_id == OWNER_ID


def test_accept_initial_inquiry_rejects_self_inquiry_and_wrong_recipient() -> None:
    accept = _load_callable("accept_initial_inquiry")
    self_err = _load_error_type("SelfInquiryNotAllowedError")
    recipient_err = _load_error_type("RecipientMismatchError")
    assert issubclass(self_err, RuntimeError)
    assert issubclass(recipient_err, RuntimeError)

    for claimed in (None, OWNER_ID, OTHER_USER_ID):
        with pytest.raises(self_err) as exc:
            accept(
                **_accept_defaults(
                    sender_user_id=OWNER_ID, claimed_recipient_user_id=claimed
                )
            )
        _assert_sanitized_domain_error(exc.value, expected_type=self_err)

    with pytest.raises(recipient_err) as rec_exc:
        accept(**_accept_defaults(claimed_recipient_user_id=OTHER_USER_ID))
    _assert_sanitized_domain_error(rec_exc.value, expected_type=recipient_err)


def test_accept_initial_inquiry_rejects_substituted_and_corrupted_listings() -> None:
    accept = _load_callable("accept_initial_inquiry")

    # P2: Valid, publicly eligible substituted listing must be rejected cleanly.
    substituted = _make_listing(listing_id=OTHER_LISTING_ID)
    with pytest.raises(InquiryValidationError) as sub_exc:
        accept(**_accept_defaults(requested_listing_id=LISTING_ID, listing=substituted))
    _assert_sanitized_error(sub_exc.value)

    # Subclassed ModerationListing rejected.
    listing_sub = _ListingSubclass(
        draft=_make_listing().draft,
        status=ListingStatus.APPROVED,
        content_version=1,
        approved_content_version=1,
        is_active=True,
        is_restricted=False,
    )

    # Contradictory moderation states (listings/domain/submission.py:138-148)
    # and corrupted nested values.
    draft_active = _make_listing()
    _corrupt(draft_active, status=ListingStatus.DRAFT, is_active=True)

    pending_no_sub = _make_listing()
    _corrupt(
        pending_no_sub,
        status=ListingStatus.PENDING_MODERATION,
        approved_content_version=None,
        is_active=False,
        active_submission_id=None,
    )

    approved_with_sub = _make_listing()
    _corrupt(approved_with_sub, active_submission_id=SUBMISSION_ID)

    approved_gt_current = _make_listing()
    _corrupt(approved_gt_current, content_version=1, approved_content_version=2)

    bad_status = _make_listing()
    _corrupt(bad_status, status="APPROVED")

    bad_version = _make_listing()
    _corrupt(bad_version, content_version=0)

    bad_active_type = _make_listing()
    _corrupt(bad_active_type, is_active=1)

    bad_owner_nested = _make_listing()
    _corrupt(bad_owner_nested.draft, owner_user_id=_UserIdSubclass(OWNER_ID.value))

    bad_sub_id_nested = _make_listing(
        status=ListingStatus.PENDING_MODERATION,
        approved_content_version=None,
        is_active=False,
        active_submission_id=SUBMISSION_ID,
    )
    _corrupt(bad_sub_id_nested, active_submission_id="not-a-submission-id")

    for bad_listing in (
        object(),
        listing_sub,
        draft_active,
        pending_no_sub,
        approved_with_sub,
        approved_gt_current,
        bad_status,
        bad_version,
        bad_active_type,
        bad_owner_nested,
        bad_sub_id_nested,
    ):
        with pytest.raises(InquiryValidationError) as exc:
            accept(**_accept_defaults(listing=bad_listing))
        _assert_sanitized_error(exc.value)


def test_accept_rejects_invalid_inputs_and_mismatched_conversation() -> None:
    accept = _load_callable("accept_initial_inquiry")
    conv_id_ctor = _load_callable("ConversationId")
    conv_ctor = _load_callable("InquiryConversation")
    text_cls = _load_inquiry_message_text()

    bad_text = text_cls("Valid")
    _corrupt(bad_text, value=f" {SENTINEL_BODY}\t")
    bad_req_listing = ListingId(LISTING_ID.value)
    _corrupt(bad_req_listing, value="bad")
    bad_sender = UserId(RENTER_ID.value)
    _corrupt(bad_sender, value=None)
    bad_claimed = UserId(OWNER_ID.value)
    _corrupt(bad_claimed, value=_UUIDSubclass(int=77))

    wrong_listing_conv = conv_ctor(
        conv_id_ctor(CONV_UUID), OTHER_LISTING_ID, RENTER_ID, OWNER_ID, NOW
    )
    wrong_renter_conv = conv_ctor(
        conv_id_ctor(CONV_UUID), LISTING_ID, OTHER_USER_ID, OWNER_ID, NOW
    )
    wrong_owner_conv = conv_ctor(
        conv_id_ctor(CONV_UUID), LISTING_ID, RENTER_ID, OTHER_USER_ID, NOW
    )
    future_conv = conv_ctor(
        conv_id_ctor(CONV_UUID),
        LISTING_ID,
        RENTER_ID,
        OWNER_ID,
        NOW + timedelta(minutes=10),
    )
    corrupted_conv = conv_ctor(
        conv_id_ctor(CONV_UUID), LISTING_ID, RENTER_ID, OWNER_ID, NOW
    )
    _corrupt(corrupted_conv, owner_user_id="corrupted")

    bad_overrides: tuple[dict[str, object], ...] = (
        {"requested_listing_id": _ListingIdSubclass(LISTING_ID.value)},
        {"requested_listing_id": bad_req_listing},
        {"sender_user_id": _UserIdSubclass(RENTER_ID.value)},
        {"sender_user_id": bad_sender},
        {"text": SENTINEL_BODY},
        {"text": bad_text},
        {"conversation_id": CONV_UUID},
        {"message_id": MSG_UUID},
        {"intent_id": INTENT_UUID},
        {"accepted_at": datetime(2026, 2, 10, 12, 0)},
        {"accepted_at": datetime(2026, 2, 10, 14, 0, tzinfo=PLUS_TWO)},
        {"accepted_at": _DatetimeSubclass(2026, 2, 10, 12, 0, tzinfo=UTC)},
        {"claimed_recipient_user_id": _UserIdSubclass(OWNER_ID.value)},
        {"claimed_recipient_user_id": bad_claimed},
        {"correlation_id": f"{SENTINEL_CORR} bad"},
        {"correlation_id": _StrSubclass(SENTINEL_CORR)},
        {"existing_conversation": object()},
        {"existing_conversation": wrong_listing_conv},
        {"existing_conversation": wrong_renter_conv},
        {"existing_conversation": wrong_owner_conv},
        {"existing_conversation": future_conv, "accepted_at": NOW},
        {"existing_conversation": corrupted_conv},
    )
    for overrides in bad_overrides:
        with pytest.raises(InquiryValidationError) as exc:
            accept(**_accept_defaults(**overrides))
        _assert_sanitized_error(exc.value)


def test_initial_inquiry_module_preserves_domain_ast_import_boundary() -> None:
    _load_callable("accept_initial_inquiry")
    module_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "marketplace"
        / "inquiries"
        / "domain"
        / "initial_inquiry.py"
    )
    allowed_prefixes = (
        "marketplace.inquiries.domain",
        "marketplace.identity.domain",
        "marketplace.listings.domain",
    )
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            imported = [node.module or ""]
        else:
            continue
        for name in imported:
            assert ".application" not in name and ".infrastructure" not in name, name
            assert not name.startswith("marketplace.outbox"), name
            assert name.split(".")[0] in stdlib_module_names or any(
                name == prefix or name.startswith(f"{prefix}.")
                for prefix in allowed_prefixes
            ), name
