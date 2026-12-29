"""Strict wire encoding, bounded header checks and decoding for Discovery v1."""

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import httpx

from telegram_gateway.discovery.domain.criteria import SearchDraft
from telegram_gateway.discovery.domain.detail import PublicListingDetail
from telegram_gateway.discovery.domain.results import SearchItem, SearchPage
from telegram_gateway.identity.contract import GatewayContractErrorCode as Code
from telegram_gateway.identity.infrastructure.parsing import safe_correlation
from telegram_gateway.listings import draft_values as dv

MAX_REQUEST_BYTES = 8192
MAX_RESPONSE_BYTES = 262_144

_COORD_RE = re.compile(r"[+-]?[0-9]+(?:\.[0-9]{1,6})?", re.ASCII)
_MONEY_RE = re.compile(r"(?:0|[1-9][0-9]{0,15})\.[0-9]{2}", re.ASCII)
_UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.ASCII)
_UTC_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{6})?Z", re.ASCII
)
_RETRY_RE = re.compile(r"[1-9][0-9]{0,9}", re.ASCII)

_PRICE_KEYS = frozenset("amount currency period_unit".split())
_SEARCH_KEYS = frozenset(
    "items has_more next_offset navigation_limit_reached limit offset".split()
)
_ITEM_KEYS = frozenset(
    "listing_id title category price city_label photo_count created_at "
    "distance_bucket_km".split()
)
_DETAIL_KEYS = frozenset(
    "listing_id title description rental_terms category price city_label "
    "photo_positions contact_mode created_at updated_at".split()
)
_ERROR_KEYS = frozenset(("code", "message", "correlation_id"))
_PROXY_STATUSES = frozenset((502, 503, 504))
_ERROR_CODES: dict[int, tuple[str, ...]] = {
    400: ("VALIDATION_ERROR",),
    401: ("UNAUTHORIZED_SERVICE",),
    403: ("ACTOR_MISMATCH", "LEGAL_RECORDS_REQUIRED", "FORBIDDEN"),
    404: ("UNREGISTERED",),
    422: ("VALIDATION_ERROR",),
    429: ("RATE_LIMITED",),
    500: ("UNAVAILABLE",),
    503: ("UNAVAILABLE",),
}


def _fmt_dec(value: Decimal, pattern: re.Pattern[str]) -> str:
    rendered = format(value, "f")
    if pattern.fullmatch(rendered) is None:
        raise ValueError("Invalid exact decimal")
    return rendered


def serialize_search_payload(
    payload: dict[str, object], *, max_bytes: int = MAX_REQUEST_BYTES
) -> bytes:
    raw = json.dumps(
        payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    if len(raw) > max_bytes:
        raise ValueError("Search payload exceeds maximum wire size")
    return raw


def encode_search_request(draft: SearchDraft, offset: int) -> tuple[SearchDraft, bytes]:
    n = draft.with_exact_prices()
    radius: dict[str, object] | None = None
    if n.radius_km is not None:
        if n.latitude is None or n.longitude is None:
            raise ValueError("Missing radius coordinates")
        radius = {
            "latitude": _fmt_dec(n.latitude, _COORD_RE),
            "longitude": _fmt_dec(n.longitude, _COORD_RE),
            "radius_km": n.radius_km,
        }
    price: dict[str, object] | None = None
    if n.currency is not None:
        if n.period_unit is None:
            raise ValueError("Missing rental period unit")
        lo, hi = n.min_price, n.max_price
        price = {
            "currency": n.currency.value,
            "period_unit": n.period_unit.value,
            "min_amount": None if lo is None else _fmt_dec(lo, _MONEY_RE),
            "max_amount": None if hi is None else _fmt_dec(hi, _MONEY_RE),
        }
    payload: dict[str, object] = {
        "keyword": n.keyword,
        "city_id": None if n.city_id is None else str(n.city_id),
        "radius": radius,
        "price": price,
        "sort": n.sort.value,
        "limit": n.limit,
        "offset": offset,
        "claimed_telegram_user_id": n.telegram_user_id,
    }
    return n, serialize_search_payload(payload)


def has_valid_stream_headers(
    headers: httpx.Headers, *, max_bytes: int = MAX_RESPONSE_BYTES
) -> bool:
    enc = headers.get_list("content-encoding")
    if enc and (len(enc) != 1 or enc[0].strip().lower() != "identity"):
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


def _content_type_kind(headers: httpx.Headers) -> str:
    types = headers.get_list("content-type")
    if len(types) > 1:
        return "invalid"
    if len(types) == 1:
        media = types[0].split(";", 1)[0].strip().lower()
        return "json" if media == "application/json" else "non_json"
    return "non_json"


def _has_matching_trace(
    headers: httpx.Headers, trace: str, *, allow_absent: bool = False
) -> bool:
    traces = headers.get_list("x-correlation-id")
    if not traces:
        return allow_absent
    return len(traces) == 1 and safe_correlation(traces[0]) == trace


def is_valid_json_success(headers: httpx.Headers, trace: str) -> bool:
    return _content_type_kind(headers) == "json" and _has_matching_trace(headers, trace)


def _decode_json_object(raw: bytes) -> dict[str, object]:
    if not raw:
        raise ValueError("Empty JSON body")

    def reject(_v: str) -> object:
        raise ValueError("Non-finite JSON")

    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return out

    parsed = json.loads(
        raw.decode("utf-8"), parse_constant=reject, object_pairs_hook=unique
    )
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object")
    return parsed


def _req_str(value: object) -> str:
    if type(value) is not str:
        raise ValueError("Expected string")
    return value


def _req_int(value: object) -> int:
    if type(value) is not int:
        raise ValueError("Expected integer")
    return value


def _parse_uuid(value: object) -> UUID:
    raw = _req_str(value)
    if _UUID_RE.fullmatch(raw) is None or str(parsed := UUID(raw)) != raw:
        raise ValueError("Expected canonical UUID")
    return parsed


def _parse_utc(value: object) -> datetime:
    raw = _req_str(value)
    if _UTC_RE.fullmatch(raw) is None:
        raise ValueError("Expected canonical UTC timestamp")
    dt = datetime.fromisoformat(raw)
    if (
        dt.utcoffset() != timedelta(0)
        or dt.astimezone(UTC).isoformat().replace("+00:00", "Z") != raw
    ):
        raise ValueError("Non-canonical UTC timestamp")
    return dt


def _parse_price(
    value: object,
) -> tuple[Decimal, dv.GatewayCurrency, dv.GatewayRentalPeriodUnit]:
    if not isinstance(value, dict) or value.keys() != _PRICE_KEYS:
        raise ValueError("Invalid price object")
    amt = _req_str(value["amount"])
    if _MONEY_RE.fullmatch(amt) is None:
        raise ValueError("Invalid canonical money")
    curr = dv.GatewayCurrency(_req_str(value["currency"]))
    unit = dv.GatewayRentalPeriodUnit(_req_str(value["period_unit"]))
    return Decimal(amt), curr, unit


def _parse_search_item(raw: object) -> SearchItem:
    if not isinstance(raw, dict) or raw.keys() != _ITEM_KEYS:
        raise ValueError("Invalid search item")
    photos, dist = raw["photo_count"], raw["distance_bucket_km"]
    if type(photos) is not int or (dist is not None and type(dist) is not int):
        raise ValueError("Invalid search item counts")
    amt, curr, unit = _parse_price(raw["price"])
    cat = dv.GatewayListingCategory(_req_str(raw["category"]))
    lid, created = _parse_uuid(raw["listing_id"]), _parse_utc(raw["created_at"])
    title, city = _req_str(raw["title"]), _req_str(raw["city_label"])
    return SearchItem(lid, title, cat, amt, curr, unit, city, photos, created, dist)


def parse_search_page(raw: bytes, draft: SearchDraft, offset: int) -> SearchPage:
    body = _decode_json_object(raw)
    if body.keys() != _SEARCH_KEYS:
        raise ValueError("Unexpected search page keys")
    items_raw, more = body["items"], body["has_more"]
    next_off, hit = body["next_offset"], body["navigation_limit_reached"]
    lim, off = body["limit"], body["offset"]
    if not (
        type(items_raw) is list
        and type(lim) is int
        and lim == draft.limit
        and type(off) is int
        and off == offset
        and type(more) is bool
        and type(hit) is bool
        and (next_off is None or type(next_off) is int)
        and more == (next_off is not None)
    ):
        raise ValueError("Invalid search pagination")
    page = SearchPage(tuple(_parse_search_item(e) for e in items_raw), next_off, hit)
    if not page.valid_for(draft, offset):
        raise ValueError("Search page failed domain validation")
    return page


def parse_public_detail(raw: bytes, expected_listing_id: UUID) -> PublicListingDetail:
    body = _decode_json_object(raw)
    if body.keys() != _DETAIL_KEYS:
        raise ValueError("Unexpected detail keys")
    pos = body["photo_positions"]
    if type(pos) is not list:
        raise ValueError("Invalid photo positions")
    positions = tuple(_req_int(p) for p in pos)
    amt, curr, unit = _parse_price(body["price"])
    cat = dv.GatewayListingCategory(_req_str(body["category"]))
    mode = dv.GatewayContactMode(_req_str(body["contact_mode"]))
    item = PublicListingDetail(
        _parse_uuid(body["listing_id"]),
        _req_str(body["title"]),
        _req_str(body["description"]),
        _req_str(body["rental_terms"]),
        cat,
        amt,
        curr,
        unit,
        _req_str(body["city_label"]),
        positions,
        mode,
        _parse_utc(body["created_at"]),
        _parse_utc(body["updated_at"]),
    )
    if not item.valid_for(expected_listing_id):
        raise ValueError("Detail failed domain validation")
    return item


def _extract_error_code(raw: bytes, trace: str) -> str | None:
    try:
        body = _decode_json_object(raw)
    except UnicodeDecodeError, ValueError, RecursionError:
        return None
    if list(body.keys()) != ["error"] or not isinstance(err := body["error"], dict):
        return None
    if err.keys() != _ERROR_KEYS:
        return None
    code, msg, cid = err["code"], err["message"], err["correlation_id"]
    if (
        type(code) is str
        and type(msg) is str
        and bool(msg.strip())
        and type(cid) is str
        and safe_correlation(cid) == trace
    ):
        return code
    return None


def parse_error_outcome(
    status: int,
    headers: httpx.Headers,
    raw: bytes,
    *,
    trace: str,
    allow_not_found: bool,
) -> Code | None:
    kind = _content_type_kind(headers)
    if kind != "json":
        ok = (
            kind == "non_json"
            and status in _PROXY_STATUSES
            and _has_matching_trace(headers, trace, allow_absent=True)
        )
        return Code.UNAVAILABLE if ok else Code.INVALID_RESPONSE
    if not _has_matching_trace(headers, trace):
        return Code.INVALID_RESPONSE
    machine = _extract_error_code(raw, trace)
    if machine is None:
        return Code.INVALID_RESPONSE
    if allow_not_found and status == 404 and machine == "NOT_FOUND":
        return None
    if machine not in _ERROR_CODES.get(status, ()):
        return Code.INVALID_RESPONSE
    retry = headers.get_list("retry-after")
    if status == 429 and (
        len(retry) != 1 or _RETRY_RE.fullmatch(retry[0].strip()) is None
    ):
        return Code.INVALID_RESPONSE
    return Code(machine)
