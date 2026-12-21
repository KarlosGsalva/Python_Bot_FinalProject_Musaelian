"""Strict v1 AMQP envelope deserialization and data minimization."""

import json
import re
from datetime import UTC, datetime
from uuid import UUID

from notification.delivery.domain import values as v
from notification.rabbitmq.protocols import BrokerEnvelopeMessage
from notification.rabbitmq.settings import MARKETPLACE_EVENTS_EXCHANGE

MALFORMED_ENVELOPE = "MALFORMED_ENVELOPE"
UNSUPPORTED_EVENT_TYPE = "UNSUPPORTED_EVENT_TYPE"

_MAX_INT32 = 2**31 - 1
_UTC_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$"
)
_SUPPORTED = {cat.value: cat for cat in v.NotificationCategory}
_COMMON_KEYS = frozenset(
    (
        "event_id",
        "event_type",
        "occurred_at",
        "correlation_id",
        "listing_id",
        "owner_user_id",
        "content_version",
        "decision_id",
        "submission_id",
    )
)
_CATEGORY_KEYS = {
    v.NotificationCategory.LISTING_MODERATION_APPROVED: _COMMON_KEYS
    | {"is_public_eligible"},
    v.NotificationCategory.LISTING_MODERATION_REJECTED: _COMMON_KEYS
    | {"reason_code", "reason_text"},
}


class EnvelopeValidationError(ValueError):
    """Sanitized permanent envelope rejection carrying only a controlled code."""

    def __init__(self, outcome_code: str) -> None:
        self.outcome_code = outcome_code
        super().__init__(outcome_code)


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise EnvelopeValidationError(MALFORMED_ENVELOPE)
        result[key] = value
    return result


def _reject_constant(_token: str) -> object:
    raise EnvelopeValidationError(MALFORMED_ENVELOPE)


def _parse_uuid(value: object) -> UUID:
    if type(value) is not str:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE)
    try:
        parsed = UUID(value)
    except ValueError:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE) from None
    if str(parsed) != value:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE)
    return parsed


def _parse_occurred_at(raw: object, amqp_timestamp: datetime | None) -> datetime:
    if type(raw) is not str or not _UTC_ISO_RE.fullmatch(raw):
        raise EnvelopeValidationError(MALFORMED_ENVELOPE)
    try:
        occurred_at = v.utc(datetime.fromisoformat(raw))
    except ValueError, v.NotificationValidationError:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE) from None
    if amqp_timestamp is not None:
        try:
            ts = v.utc(amqp_timestamp)
        except v.NotificationValidationError:
            raise EnvelopeValidationError(MALFORMED_ENVELOPE) from None
        if ts.microsecond != 0 or ts != occurred_at.replace(microsecond=0):
            raise EnvelopeValidationError(MALFORMED_ENVELOPE)
    return occurred_at.astimezone(UTC)


def _decode_json_object(body: object) -> dict[str, object]:
    if type(body) is not bytes or not body:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE)
    try:
        parsed = json.loads(
            body.decode("utf-8", errors="strict"),
            object_pairs_hook=_strict_object,
            parse_constant=_reject_constant,
        )
    except UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE) from None
    if type(parsed) is not dict:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE)
    return parsed


def _validate_category_fields(
    category: v.NotificationCategory, payload: dict[str, object]
) -> None:
    if set(payload.keys()) != _CATEGORY_KEYS[category]:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE)
    if category is v.NotificationCategory.LISTING_MODERATION_APPROVED:
        if type(payload["is_public_eligible"]) is not bool:
            raise EnvelopeValidationError(MALFORMED_ENVELOPE)
        return
    try:
        v.require_machine_code(payload["reason_code"])
    except v.NotificationValidationError:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE) from None
    reason_text = payload["reason_text"]
    if type(reason_text) is not str or not reason_text.strip() or "\x00" in reason_text:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE)


def _validate_correlation(payload: dict[str, object], amqp_corr: object) -> str | None:
    corr = payload["correlation_id"]
    if corr is not None:
        if type(corr) is not str:
            raise EnvelopeValidationError(MALFORMED_ENVELOPE)
        try:
            v.require_machine_code(corr)
        except v.NotificationValidationError:
            raise EnvelopeValidationError(MALFORMED_ENVELOPE) from None
    if amqp_corr != corr:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE)
    return corr


def _validate_transport(message: BrokerEnvelopeMessage) -> tuple[UUID, str]:
    if (
        message.exchange != MARKETPLACE_EVENTS_EXCHANGE
        or message.content_type != "application/json"
        or message.content_encoding != "utf-8"
        or type(message.type) is not str
        or not message.type
        or message.routing_key != message.type
    ):
        raise EnvelopeValidationError(MALFORMED_ENVELOPE)
    return _parse_uuid(message.message_id), message.type


def _parse_version(value: object) -> int:
    if type(value) is not int or not 1 <= value <= _MAX_INT32:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE)
    return value


def parse_moderation_envelope(
    message: BrokerEnvelopeMessage,
) -> v.LogicalNotificationIntent:
    """Validate AMQP headers and JSON payload, then minimize to logical intent."""
    amqp_event_id, msg_type = _validate_transport(message)
    payload = _decode_json_object(message.body)
    if payload.get("event_type") != msg_type:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE)
    category = _SUPPORTED.get(msg_type)
    if category is None:
        raise EnvelopeValidationError(UNSUPPORTED_EVENT_TYPE)
    _validate_category_fields(category, payload)
    event_id = _parse_uuid(payload["event_id"])
    if event_id != amqp_event_id:
        raise EnvelopeValidationError(MALFORMED_ENVELOPE)
    _parse_uuid(payload["decision_id"])
    _parse_uuid(payload["submission_id"])
    return v.LogicalNotificationIntent(
        source_event_id=v.SourceEventId(event_id),
        source_event_type=msg_type,
        category=category,
        recipient_user_id=v.RecipientUserId(_parse_uuid(payload["owner_user_id"])),
        target_entity_id=v.TargetEntityId(_parse_uuid(payload["listing_id"])),
        content_version=_parse_version(payload["content_version"]),
        occurred_at=_parse_occurred_at(payload["occurred_at"], message.timestamp),
        correlation_id=_validate_correlation(payload, message.correlation_id),
    )
