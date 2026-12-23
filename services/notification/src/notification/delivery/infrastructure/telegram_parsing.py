"""Strict fail-closed response parser and error classifier for Telegram sendMessage."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx

from notification.delivery.application import worker_ports as wp
from notification.delivery.domain import classification as cl
from notification.delivery.domain import values as v
from notification.delivery.infrastructure import revalidation_retry_after as ra

MAX_TELEGRAM_RESPONSE_BYTES = 65_536
_MAX_INT64 = 2**63 - 1
_MAX_RETRY_SECONDS = _MAX_INT64 // 1_000_000
_MAX_RETRY_AFTER = timedelta(seconds=_MAX_RETRY_SECONDS)
_TF = cl.TelegramFailure
_UNREADABLE = wp.TelegramSendFailed(_TF.UNREADABLE_RESPONSE.classify())
_UNCERTAIN_5XX = wp.TelegramSendFailed(_TF.UNCERTAIN_5XX.classify())
_PRE_SEND = (
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ConnectError,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
)
_TIMEOUTS = (TimeoutError, httpx.TimeoutException)
_RESETS = (httpx.NetworkError, httpx.ProtocolError, OSError)
_UNAVAILABLE_403 = (
    "deactivated",
    "can't initiate",
    "chat not found",
    "can't send messages to bots",
)
_UNAVAILABLE_400 = (
    "chat not found",
    "user not found",
    "chat_id is empty",
    "peer_id_invalid",
    "deactivated",
    "can't initiate",
    "can't send messages to bots",
)


def _reject_constant(_value: str) -> object:
    raise ValueError("Non-finite JSON constant")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def parse_json_object(raw: bytes | None) -> dict[str, object] | None:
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


def _error_description(data: dict[str, object] | None, status: int) -> str | None:
    if data is None or data.get("ok") is not False:
        return None
    if "result" in data and data["result"] is not None:
        return None
    code, desc = data.get("error_code"), data.get("description")
    if type(code) is not int or code != status:
        return None
    if type(desc) is not str or not desc.strip():
        return None
    return desc.strip()


def _json_retry_after(data: dict[str, object] | None) -> timedelta | None:
    if data is None or data.get("ok") is not False:
        return None
    if "result" in data and data["result"] is not None:
        return None
    code = data.get("error_code")
    if code is not None and (type(code) is not int or code != 429):
        return None
    params = data.get("parameters")
    if not isinstance(params, dict):
        return None
    sec = params.get("retry_after")
    if type(sec) is not int or sec < 0:
        return None
    return timedelta(seconds=min(sec, _MAX_RETRY_SECONDS))


def _header_retry_after(headers: httpx.Headers, now: datetime) -> timedelta | None:
    values = headers.get_list("retry-after")
    if len(values) != 1:
        return None
    raw = values[0].strip(" \t")
    if raw and raw.isascii() and raw.isdigit():
        norm = raw.lstrip("0") or "0"
        if len(norm) > 13 or int(norm) > _MAX_RETRY_SECONDS:
            return _MAX_RETRY_AFTER
        return timedelta(seconds=int(norm))
    parsed = ra.parse_retry_after(headers, now)
    return None if parsed is None else min(parsed, _MAX_RETRY_AFTER)


def parse_200_response(
    raw: bytes | None, acknowledged_at: datetime
) -> wp.TelegramSendResult:
    data = parse_json_object(raw)
    if data is None or data.get("ok") is not True:
        return _UNREADABLE
    if "error_code" in data and data["error_code"] is not None:
        return _UNREADABLE
    result = data.get("result")
    if not isinstance(result, dict):
        return _UNREADABLE
    mid = result.get("message_id")
    if type(mid) is not int or not 1 <= mid <= _MAX_INT64:
        return _UNREADABLE
    return wp.TelegramSendAccepted(v.TelegramMessageId(mid), acknowledged_at)


def parse_429_response(
    raw: bytes | None, headers: httpx.Headers, now: datetime
) -> wp.TelegramSendFailed:
    delay = _json_retry_after(parse_json_object(raw))
    if delay is None:
        delay = _header_retry_after(headers, now)
    return wp.TelegramSendFailed(_TF.RATE_LIMITED.classify(delay))


def parse_error_response(status: int, raw: bytes | None) -> wp.TelegramSendFailed:
    desc = _error_description(parse_json_object(raw), status)
    if 500 <= status <= 599:
        if status == 504 or desc is None:
            return _UNCERTAIN_5XX
        return wp.TelegramSendFailed(_TF.REJECTED_5XX.classify())
    if desc is None:
        return _UNREADABLE
    low = desc.lower()
    if status == 403:
        kind = (
            _TF.CHAT_UNAVAILABLE
            if any(token in low for token in _UNAVAILABLE_403)
            else _TF.BOT_BLOCKED
        )
        return wp.TelegramSendFailed(kind.classify())
    if status == 400:
        kind = (
            _TF.CHAT_UNAVAILABLE
            if any(token in low for token in _UNAVAILABLE_400)
            else _TF.BAD_REQUEST
        )
        return wp.TelegramSendFailed(kind.classify())
    return _UNREADABLE


def classify_http_response(
    status: int, headers: httpx.Headers, raw: bytes | None, now: datetime
) -> wp.TelegramSendResult:
    if status == 401:
        return wp.TelegramSendFailed(_TF.BOT_AUTH_FAILED.classify())
    if status == 429:
        return parse_429_response(raw, headers, now)
    if status == 200:
        return parse_200_response(raw, now)
    if status in (400, 403) or 500 <= status <= 599:
        return parse_error_response(status, raw)
    return _UNREADABLE


def utc_now(clock: Callable[[], datetime]) -> datetime:
    now = clock()
    v.require(type(now) is datetime and now.utcoffset() is not None)
    return now.astimezone(UTC)


def classify_transport_error(exc: Exception) -> wp.TelegramSendFailed | None:
    if isinstance(exc, _PRE_SEND):
        return wp.TelegramSendFailed(_TF.CONNECT_BEFORE_SEND.classify())
    if isinstance(exc, _TIMEOUTS):
        return wp.TelegramSendFailed(_TF.TIMEOUT_AFTER_SEND.classify())
    if isinstance(exc, _RESETS):
        return wp.TelegramSendFailed(_TF.RESET_AFTER_SEND.classify())
    if isinstance(exc, httpx.HTTPError):
        return _UNREADABLE
    return None
