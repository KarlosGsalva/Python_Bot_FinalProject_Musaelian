"""Strict fail-closed parser for Marketplace revalidation HTTP responses."""

import json
from unicodedata import category as unicode_category
from uuid import UUID

import httpx

from notification.delivery.application import worker_ports as wp
from notification.delivery.domain import classification as cl
from notification.delivery.domain import values as v
from notification.delivery.domain.values import NotificationCategory as Category

_MAX_INT32 = 2**31 - 1
_MAX_INT64 = 2**63 - 1
_INVALID = wp.RevalidationUnavailable(
    cl.RevalidationFailure.INVALID_RESPONSE.classify()
)
_TOP_KEYS = frozenset(
    "event_id notification_category recipient_user_id target_entity_id "
    "content_version deliverable reason_code telegram_user_id context".split()
)
_APPROVED_CTX_KEYS = frozenset({"listing_title", "is_public_eligible"})
_REJECTED_CTX_KEYS = frozenset(
    {"listing_title", "rejection_reason_code", "rejection_reason_text"}
)
_REJECTION_CODES = frozenset(
    "INCOMPLETE_OR_UNCLEAR PROHIBITED_ITEM MISLEADING_OR_DUPLICATE "
    "INVALID_PRICE_OR_LOCATION POLICY_VIOLATION OTHER".split()
)


def headers_valid_for_json(headers: httpx.Headers, max_bytes: int) -> bool:
    encodings = headers.get_list("content-encoding")
    if encodings and (
        len(encodings) != 1 or encodings[0].strip().lower() != "identity"
    ):
        return False
    types = headers.get_list("content-type")
    if (
        len(types) != 1
        or types[0].split(";", 1)[0].strip().lower() != "application/json"
    ):
        return False
    lengths = headers.get_list("content-length")
    if len(lengths) > 1:
        return False
    if len(lengths) == 1:
        raw_len = lengths[0].strip()
        if not raw_len.isascii() or not raw_len.isdigit():
            return False
        norm = raw_len.lstrip("0") or "0"
        if len(norm) > 10 or int(norm) > max_bytes:
            return False
    return True


def _reject_constant(_value: str) -> object:
    raise ValueError("Non-finite JSON constant")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _parse_json_object(raw: bytes) -> dict[str, object] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except UnicodeDecodeError, ValueError, RecursionError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _canonical_uuid(value: object) -> UUID | None:
    if type(value) is not str:
        return None
    try:
        parsed = UUID(value)
    except ValueError:
        return None
    return parsed if str(parsed) == value else None


def _single_line_text(value: object, *, minimum: int, maximum: int) -> str | None:
    if type(value) is not str or any(
        unicode_category(ch) in {"Cc", "Zl", "Zp", "Cs"} for ch in value
    ):
        return None
    stripped = value.strip()
    return stripped if minimum <= len(stripped) <= maximum else None


def _matches_identity(data: dict[str, object], req: wp.RevalidationRequest) -> bool:
    ev_id = _canonical_uuid(data["event_id"])
    rec_id = _canonical_uuid(data["recipient_user_id"])
    tgt_id = _canonical_uuid(data["target_entity_id"])
    cat = data["notification_category"]
    ver = data["content_version"]
    return (
        ev_id == req.source_event_id.value
        and type(cat) is str
        and cat == req.category.value
        and rec_id == req.recipient_user_id.value
        and tgt_id == req.target_entity_id.value
        and type(ver) is int
        and 1 <= ver <= _MAX_INT32
        and ver == req.content_version
    )


def _parse_context(raw: object, category: Category) -> wp.ModerationContext | None:
    if not isinstance(raw, dict):
        return None
    if category is Category.LISTING_MODERATION_APPROVED:
        if raw.keys() != _APPROVED_CTX_KEYS:
            return None
        title = _single_line_text(raw["listing_title"], minimum=3, maximum=120)
        eligible = raw["is_public_eligible"]
        if title is None or type(eligible) is not bool:
            return None
        return wp.ModerationContext(category, title, is_public_eligible=eligible)
    if raw.keys() != _REJECTED_CTX_KEYS:
        return None
    title = _single_line_text(raw["listing_title"], minimum=3, maximum=120)
    code = raw["rejection_reason_code"]
    text = _single_line_text(raw["rejection_reason_text"], minimum=3, maximum=500)
    if (
        title is None
        or type(code) is not str
        or code not in _REJECTION_CODES
        or text is None
    ):
        return None
    return wp.ModerationContext(
        category, title, rejection_reason_code=code, rejection_reason_text=text
    )


def _parse_denial(reason: object, tg_id: object, ctx: object) -> wp.RevalidationResult:
    if tg_id is not None or ctx is not None:
        return _INVALID
    try:
        v.require_machine_code(reason)
    except v.NotificationValidationError:
        return _INVALID
    return wp.RevalidationDenied(str(reason))


def parse_revalidation_body(
    raw: bytes, request: wp.RevalidationRequest
) -> wp.RevalidationResult:
    data = _parse_json_object(raw)
    if data is None or data.keys() != _TOP_KEYS or not _matches_identity(data, request):
        return _INVALID
    deliverable = data["deliverable"]
    if type(deliverable) is not bool:
        return _INVALID
    reason, tg_id = data["reason_code"], data["telegram_user_id"]
    if not deliverable:
        return _parse_denial(reason, tg_id, data["context"])
    if reason is not None or type(tg_id) is not int or not 1 <= tg_id <= _MAX_INT64:
        return _INVALID
    context = _parse_context(data["context"], request.category)
    if context is None:
        return _INVALID
    return wp.RevalidationApproved(
        request.source_event_id,
        request.recipient_user_id,
        request.target_entity_id,
        request.content_version,
        v.TelegramDestinationId(tg_id),
        context,
    )
