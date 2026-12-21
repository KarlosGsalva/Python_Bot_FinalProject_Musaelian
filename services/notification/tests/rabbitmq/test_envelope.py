"""Unit tests for strict Notification RabbitMQ v1 envelope deserialization."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

from notification.delivery.domain.values import (
    LogicalNotificationIntent,
    NotificationCategory,
    RecipientUserId,
    SourceEventId,
    TargetEntityId,
)
from notification.delivery.infrastructure.envelope import (
    MALFORMED_ENVELOPE,
    UNSUPPORTED_EVENT_TYPE,
    EnvelopeValidationError,
    parse_moderation_envelope,
)

_OCCURRED = datetime(2026, 12, 21, 14, 15, 16, 654321, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class FakeEnvelopeMessage:
    body: bytes
    exchange: str | None = "marketplace.events"
    routing_key: str | None = "listing.moderation.approved.v1"
    content_type: str | None = "application/json"
    content_encoding: str | None = "utf-8"
    message_id: str | None = None
    correlation_id: str | None = "corr-123"
    type: str | None = "listing.moderation.approved.v1"
    timestamp: datetime | None = datetime(2026, 12, 21, 14, 15, 16, tzinfo=UTC)


def _approved_payload(
    *,
    event_id: UUID | None = None,
    correlation_id: str | None = "corr-123",
    occurred_at: str = "2026-12-21T14:15:16.654321Z",
    content_version: object = 3,
    is_public_eligible: object = True,
) -> tuple[UUID, dict[str, object]]:
    eid = event_id or uuid4()
    return eid, {
        "event_id": str(eid),
        "event_type": "listing.moderation.approved.v1",
        "occurred_at": occurred_at,
        "correlation_id": correlation_id,
        "listing_id": str(uuid4()),
        "owner_user_id": str(uuid4()),
        "content_version": content_version,
        "decision_id": str(uuid4()),
        "submission_id": str(uuid4()),
        "is_public_eligible": is_public_eligible,
    }


def _rejected_payload(
    *,
    event_id: UUID | None = None,
    reason_code: object = "INCOMPLETE_INFO",
    reason_text: object = "Добавьте описание товара",
) -> tuple[UUID, dict[str, object]]:
    eid = event_id or uuid4()
    return eid, {
        "event_id": str(eid),
        "event_type": "listing.moderation.rejected.v1",
        "occurred_at": "2026-12-21T14:15:16Z",
        "correlation_id": None,
        "listing_id": str(uuid4()),
        "owner_user_id": str(uuid4()),
        "content_version": 2**31 - 1,
        "decision_id": str(uuid4()),
        "submission_id": str(uuid4()),
        "reason_code": reason_code,
        "reason_text": reason_text,
    }


def _make_message(
    payload: Mapping[str, object],
    *,
    event_id: UUID,
    event_type: str = "listing.moderation.approved.v1",
    correlation_id: str | None = "corr-123",
    exchange: str | None = "marketplace.events",
    routing_key: str | None = None,
    content_type: str | None = "application/json",
    content_encoding: str | None = "utf-8",
    message_id: str | None = "__DEFAULT__",
    msg_type: str | None = "__DEFAULT__",
    timestamp: datetime | None = datetime(2026, 12, 21, 14, 15, 16, tzinfo=UTC),
) -> FakeEnvelopeMessage:
    return FakeEnvelopeMessage(
        body=json.dumps(dict(payload)).encode("utf-8"),
        exchange=exchange,
        routing_key=event_type if routing_key is None else routing_key,
        content_type=content_type,
        content_encoding=content_encoding,
        message_id=str(event_id) if message_id == "__DEFAULT__" else message_id,
        correlation_id=correlation_id,
        type=event_type if msg_type == "__DEFAULT__" else msg_type,
        timestamp=timestamp,
    )


def test_parses_approved_envelope_with_microsecond_timestamp() -> None:
    eid, payload = _approved_payload()
    msg = _make_message(payload, event_id=eid)
    intent = parse_moderation_envelope(msg)
    assert intent == LogicalNotificationIntent(
        source_event_id=SourceEventId(eid),
        source_event_type="listing.moderation.approved.v1",
        category=NotificationCategory.LISTING_MODERATION_APPROVED,
        recipient_user_id=RecipientUserId(UUID(str(payload["owner_user_id"]))),
        target_entity_id=TargetEntityId(UUID(str(payload["listing_id"]))),
        content_version=3,
        occurred_at=_OCCURRED,
        correlation_id="corr-123",
    )


def test_parses_rejected_envelope_and_discards_reason_text() -> None:
    eid, payload = _rejected_payload(reason_text="Секретная причина отклонения")
    msg = _make_message(
        payload,
        event_id=eid,
        event_type="listing.moderation.rejected.v1",
        correlation_id=None,
    )
    intent = parse_moderation_envelope(msg)
    assert intent.category is NotificationCategory.LISTING_MODERATION_REJECTED
    assert intent.content_version == 2**31 - 1
    assert intent.correlation_id is None
    assert "Секретная" not in repr(intent)


def test_classifies_unsupported_event_type_cleanly() -> None:
    eid = uuid4()
    payload = {
        "event_id": str(eid),
        "event_type": "listing.availability.changed.v1",
        "occurred_at": "2026-12-21T14:15:16Z",
        "correlation_id": None,
        "listing_id": str(uuid4()),
        "owner_user_id": str(uuid4()),
        "content_version": 1,
        "change_kind": "DEACTIVATED",
        "is_public_eligible": False,
        "audit_id": None,
    }
    msg = _make_message(
        payload,
        event_id=eid,
        event_type="listing.availability.changed.v1",
        correlation_id=None,
    )
    with pytest.raises(EnvelopeValidationError) as exc_info:
        parse_moderation_envelope(msg)
    assert exc_info.value.outcome_code == UNSUPPORTED_EVENT_TYPE
    assert exc_info.value.args == (UNSUPPORTED_EVENT_TYPE,)


@pytest.mark.parametrize(
    "overrides",
    [
        {"exchange": "wrong.exchange"},
        {"exchange": ""},
        {"content_type": "text/plain"},
        {"content_encoding": "latin-1"},
        {"message_id": None},
        {"message_id": ""},
        {"message_id": str(uuid4())},
        {"type": None},
        {"type": ""},
        {"type": "listing.moderation.rejected.v1"},
        {"routing_key": "listing.moderation.rejected.v1"},
        {"correlation_id": None},
        {"correlation_id": "other-corr"},
        {"timestamp": datetime(2026, 12, 21, 14, 15, 17, tzinfo=UTC)},
        {"timestamp": datetime(2026, 12, 21, 14, 15, 16, 1, tzinfo=UTC)},
        {"timestamp": datetime(2026, 12, 21, 14, 15, 16)},
        {
            "timestamp": datetime(
                2026, 12, 21, 16, 15, 16, tzinfo=timezone(timedelta(hours=2))
            )
        },
    ],
)
def test_rejects_invalid_amqp_transport_properties(
    overrides: dict[str, object],
) -> None:
    eid, payload = _approved_payload()
    msg = replace(_make_message(payload, event_id=eid), **overrides)
    with pytest.raises(EnvelopeValidationError) as exc_info:
        parse_moderation_envelope(msg)
    assert exc_info.value.outcome_code == MALFORMED_ENVELOPE
    assert exc_info.value.args == (MALFORMED_ENVELOPE,)


def test_rejects_duplicate_json_keys_and_invalid_json_bodies() -> None:
    eid, payload = _approved_payload()
    raw = json.dumps(payload)
    dup = raw[:-1] + ',"content_version":99}'
    for bad_body in (
        b"",
        b"\xff\xfe",
        b"[]",
        b'{"a": NaN}',
        dup.encode("utf-8"),
    ):
        msg = FakeEnvelopeMessage(body=bad_body, message_id=str(eid))
        with pytest.raises(EnvelopeValidationError) as exc_info:
            parse_moderation_envelope(msg)
        assert exc_info.value.outcome_code == MALFORMED_ENVELOPE


def test_rejects_missing_correlation_key_extra_keys_and_invalid_content_version() -> (
    None
):
    eid, payload = _approved_payload()
    missing_corr = dict(payload)
    del missing_corr["correlation_id"]
    with pytest.raises(EnvelopeValidationError) as exc_info:
        parse_moderation_envelope(
            _make_message(missing_corr, event_id=eid, correlation_id=None)
        )
    assert exc_info.value.outcome_code == MALFORMED_ENVELOPE

    extra_key = {**payload, "unexpected": 1}
    with pytest.raises(EnvelopeValidationError):
        parse_moderation_envelope(_make_message(extra_key, event_id=eid))

    for bad_version in (0, -1, True, False, 1.5, "1", 2**31, 2**63):
        eid2, bad_payload = _approved_payload(content_version=bad_version)
        with pytest.raises(EnvelopeValidationError) as exc_info:
            parse_moderation_envelope(_make_message(bad_payload, event_id=eid2))
        assert exc_info.value.outcome_code == MALFORMED_ENVELOPE


@pytest.mark.parametrize(
    "bad_ts",
    [
        "2026-12-21T14:15:16.1234567Z",
        "2026-12-21T14:15:16.123456789Z",
        "2026-12-21T14:15:16+02:00",
        "2026-12-21T14:15:16",
        "2026-12-21",
        "2026-12-21 14:15:16Z",
        "2026-02-30T14:15:16Z",
    ],
)
def test_rejects_invalid_or_lossy_timestamp_precision(bad_ts: str) -> None:
    eid, payload = _approved_payload(occurred_at=bad_ts)
    with pytest.raises(EnvelopeValidationError) as exc_info:
        parse_moderation_envelope(_make_message(payload, event_id=eid))
    assert exc_info.value.outcome_code == MALFORMED_ENVELOPE


@pytest.mark.parametrize(
    ("reason_code", "reason_text"),
    [
        ("INCOMPLETE_INFO", ""),
        ("INCOMPLETE_INFO", "   \t\n  "),
        ("INCOMPLETE_INFO", 123),
        ("", "Valid reason"),
        ("   ", "Valid reason"),
        ("BAD CODE WITH SPACE", "Valid reason"),
    ],
)
def test_rejects_invalid_or_whitespace_rejection_reasons_without_leaking(
    reason_code: object, reason_text: object
) -> None:
    eid, payload = _rejected_payload(reason_code=reason_code, reason_text=reason_text)
    msg = _make_message(
        payload,
        event_id=eid,
        event_type="listing.moderation.rejected.v1",
        correlation_id=None,
    )
    with pytest.raises(EnvelopeValidationError) as exc_info:
        parse_moderation_envelope(msg)
    assert exc_info.value.outcome_code == MALFORMED_ENVELOPE
    assert exc_info.value.args == (MALFORMED_ENVELOPE,)


def test_accepts_plus_zero_utc_and_missing_amqp_timestamp() -> None:
    eid, payload = _approved_payload(occurred_at="2026-12-21T14:15:16.5+00:00")
    msg = _make_message(payload, event_id=eid, timestamp=None)
    intent = parse_moderation_envelope(msg)
    assert intent.occurred_at == datetime(2026, 12, 21, 14, 15, 16, 500000, tzinfo=UTC)


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("is_public_eligible", 1),
        ("is_public_eligible", "true"),
        ("is_public_eligible", None),
        ("decision_id", "not-a-uuid"),
        ("submission_id", str(uuid4()).upper()),
        ("listing_id", uuid4().hex),
        ("owner_user_id", ""),
        ("correlation_id", 123),
        ("correlation_id", "invalid space"),
    ],
)
def test_rejects_malformed_approved_field_values(
    field_name: str, bad_value: object
) -> None:
    eid, payload = _approved_payload()
    payload[field_name] = bad_value
    amqp_corr = (
        bad_value
        if field_name == "correlation_id" and type(bad_value) is str
        else "corr-123"
    )
    msg = _make_message(payload, event_id=eid, correlation_id=amqp_corr)
    with pytest.raises(EnvelopeValidationError) as exc_info:
        parse_moderation_envelope(msg)
    assert exc_info.value.outcome_code == MALFORMED_ENVELOPE


def test_rejects_nul_in_rejection_reason_and_verifies_aio_pika_protocol_surface() -> (
    None
):
    eid, payload = _rejected_payload(reason_text="bad\x00reason")
    msg = _make_message(
        payload,
        event_id=eid,
        event_type="listing.moderation.rejected.v1",
        correlation_id=None,
    )
    with pytest.raises(EnvelopeValidationError) as exc_info:
        parse_moderation_envelope(msg)
    assert exc_info.value.outcome_code == MALFORMED_ENVELOPE

    import aio_pika
    import aio_pika.abc

    from notification.rabbitmq.protocols import (
        BrokerChannel,
        BrokerConnection,
        BrokerEnvelopeMessage,
        BrokerIncomingMessage,
        BrokerQueue,
        ConnectFn,
    )

    def _verify_aio_pika_structural_types(
        incoming: aio_pika.abc.AbstractIncomingMessage,
        queue: aio_pika.abc.AbstractQueue,
        channel: aio_pika.abc.AbstractChannel,
        connection: aio_pika.abc.AbstractConnection,
    ) -> None:
        env: BrokerEnvelopeMessage = incoming
        msg: BrokerIncomingMessage = incoming
        q: BrokerQueue = queue
        ch: BrokerChannel = channel
        conn: BrokerConnection = connection
        connect_fn: ConnectFn = aio_pika.connect
        del env, msg, q, ch, conn, connect_fn

    assert callable(_verify_aio_pika_structural_types)


def test_rejects_oversized_json_integer_and_deep_nesting_as_malformed() -> None:
    eid, payload = _approved_payload()
    oversized = (
        json.dumps(payload)
        .replace('"content_version": 3', f'"content_version": {"9" * 5000}')
        .encode("utf-8")
    )
    deeply_nested = (b'{"a":' * 2000) + b"1" + (b"}" * 2000)
    for bad_body in (oversized, deeply_nested):
        msg = FakeEnvelopeMessage(body=bad_body, message_id=str(eid))
        with pytest.raises(EnvelopeValidationError) as exc_info:
            parse_moderation_envelope(msg)
        assert exc_info.value.outcome_code == MALFORMED_ENVELOPE
        assert exc_info.value.args == (MALFORMED_ENVELOPE,)


def test_broker_queue_protocol_requires_explicit_fail_false() -> None:
    import inspect

    from notification.rabbitmq.protocols import BrokerQueue

    fail_param = inspect.signature(BrokerQueue.get).parameters["fail"]
    assert fail_param.kind is inspect.Parameter.KEYWORD_ONLY
    assert fail_param.default is inspect.Parameter.empty
