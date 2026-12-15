"""Decode the Marketplace moderation contract and serialize decision requests."""

import json
import re
from dataclasses import fields, is_dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from typing import get_args, get_origin
from uuid import UUID

from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.infrastructure.parsing import safe_correlation
from telegram_gateway.listings import draft_contract as draft
from telegram_gateway.listings import moderation_contract as dto

Approve = dto.GatewayApproveSubmissionRequest
Reject = dto.GatewayRejectSubmissionRequest
Outcome = dto.GatewayModerationOutcome
Reason = dto.GatewayRejectionReasonCode
_ERROR_CODES = {
    400: {Code.VALIDATION_ERROR},
    401: {Code.UNAUTHORIZED_SERVICE},
    403: {Code.FORBIDDEN, Code.ACTOR_MISMATCH, Code.LEGAL_RECORDS_REQUIRED},
    404: {Code.NOT_FOUND, Code.UNREGISTERED},
    409: {Code.CONFLICT},
    422: {Code.VALIDATION_ERROR},
    429: {Code.RATE_LIMITED},
    500: {Code.UNAVAILABLE},
    503: {Code.UNAVAILABLE},
}
_UTC_TIMESTAMP = re.compile(
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]00(?::?00)?)"
)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError
    return record


def _reject_json_constant(_: str) -> object:
    raise ValueError


def decode_json(content: bytes) -> object:
    return json.loads(
        content, object_pairs_hook=_unique_fields, parse_constant=_reject_json_constant
    )


def _record(value: object, keys: set[str]) -> dict[str, object]:
    if not isinstance(value, dict) or value.keys() != keys:
        raise ValueError
    return value


def decode_dto[T](value: object, model: type[T]) -> T:
    if not is_dataclass(model):
        raise TypeError("Expected a moderation DTO")
    descriptors = fields(model)
    item = _record(value, {field.name for field in descriptors})
    if model is draft.GatewayPrice and "," in _text(item["amount"]):
        raise ValueError
    return model(
        **{
            field.name: _wire_value(item[field.name], field.type)
            for field in descriptors
        }
    )


def _wire_value(value: object, annotation: object) -> object:
    # MOD-11 validates the primitives and cross-field rules on the decoded DTO.
    args = get_args(annotation)
    if len(args) == 2 and args[1] is type(None):
        return None if value is None else _wire_value(value, args[0])
    if annotation is UUID:
        return _uuid(value)
    if annotation is datetime:
        return _timestamp(value)
    if get_origin(annotation) is tuple and len(args) == 2 and args[1] is Ellipsis:
        return tuple(_wire_value(item, args[0]) for item in _array(value))
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return annotation(_text(value))
    if isinstance(annotation, type) and is_dataclass(annotation):
        return decode_dto(value, annotation)
    return value


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError
    return value


def _array(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError
    return value


def _uuid(value: object) -> UUID:
    raw = _text(value)
    parsed = UUID(raw)
    if str(parsed) != raw:
        raise ValueError
    return parsed


def _timestamp(value: object) -> datetime:
    raw = _text(value)
    if not _UTC_TIMESTAMP.fullmatch(raw):
        raise ValueError
    return datetime.fromisoformat(raw).astimezone(UTC)


def _queue_entry(value: object) -> dto.GatewayModerationQueueEntry:
    entry = decode_dto(value, dto.GatewayModerationQueueEntry)
    if not dto.is_pending_queue_entry(entry):
        raise ValueError
    return entry


def parse_moderation_queue(body: object) -> tuple[dto.GatewayModerationQueueEntry, ...]:
    return tuple(map(_queue_entry, _array(_record(body, {"entries"})["entries"])))


def parse_decision_result(
    body: object, *, expected_submission_id: UUID, expected_outcome: Outcome
) -> dto.GatewayModerationDecisionResult:
    result = decode_dto(body, dto.GatewayModerationDecisionResult)
    if not dto.is_valid_decision_result(
        result,
        expected_submission_id=expected_submission_id,
        expected_outcome=expected_outcome,
    ):
        raise ValueError
    return result


def parse_moderation_error(
    body: object, *, status: int, header: str | None, trace: str
) -> tuple[Code, str]:
    header = safe_correlation(header)
    try:
        error = _record(
            _record(body, {"error"})["error"], {"code", "message", "correlation_id"}
        )
        code = Code(_text(error["code"]))
        correlation = safe_correlation(error["correlation_id"])
        if (
            code in _ERROR_CODES.get(status, ())
            and _text(error["message"])
            and correlation
            and header in (None, correlation)
        ):
            return code, correlation
    except ValueError:
        pass
    return Code.INVALID_RESPONSE, header or trace


def _note_payload[T: (Approve, Reject)](
    request: T, expected: type[T]
) -> dict[str, object]:
    try:
        if (
            type(request) is not expected
            or replace(request) != request
            or type(request.submission_id) is not UUID
        ):
            raise ValueError
        _uuid(str(request.submission_id))
    except ValueError, AttributeError:
        raise ValueError from None
    return (
        {}
        if request.internal_note is None
        else {"internal_note": request.internal_note}
    )


def approve_payload(request: Approve) -> dict[str, object]:
    return _note_payload(request, Approve)


def reject_payload(request: Reject) -> dict[str, object]:
    payload = _note_payload(request, Reject)
    if not any(request.reason_code is reason for reason in Reason):
        raise ValueError
    return {
        **payload,
        "reason_code": request.reason_code.value,
        "reason_text": request.reason_text,
    }
