"""Sanitization, P5 allowlist validation, and logger-class hooks for Notification."""

import logging
import re
import traceback
from collections.abc import Callable, Mapping
from typing import Any

from notification.delivery.domain import values as v

REDACTED_LOG_MESSAGE = "[redacted_log_message]"
_BOT_PATH_RE = re.compile(r"/bot[0-9]+:[A-Za-z0-9_-]+")
_BOT_TOKEN_RE = re.compile(r"(?<![0-9])[1-9][0-9]{0,18}:[A-Za-z0-9_-]{20,}")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_UTC_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
_POS_INT_RE = re.compile(r"^[1-9][0-9]{0,18}$")
_CONSUMER_PREFIX = "notification.consumer."
_CONSUMER_EVENTS = frozenset(
    "broker_failure post_ack_reload_failed post_ack_persist_failed ambiguous_ack "
    "permanently_rejected transient_failure ambiguous_settlement "
    "accepted duplicate idle".split()
)
_CTRLS = [*range(32), 127, *range(128, 160), 0x2028, 0x2029]
_CONTROLS = {**dict.fromkeys(_CTRLS), 13: " ", 10: " "}
_CATS = frozenset(c.value for c in v.NotificationCategory)
_OUTCOMES = frozenset(o.value for o in v.DeliveryOutcome)
_P5 = (
    "correlation_id event_id job_id attempt_id attempt_number "
    "category outcome outcome_code next_retry_at"
)
_P5_KEYS = frozenset(_P5.split())
_STD_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__)
_ALLOWED_ATTRS = _STD_ATTRS | {"asctime", "message"} | _P5_KEYS


def valid_machine_code(value: object) -> str | None:
    try:
        v.require_machine_code(value)
    except v.NotificationValidationError:
        return None
    return value if type(value) is str else None


def sanitize_text(text: str) -> str:
    text = _BOT_PATH_RE.sub("/bot[REDACTED]", text)
    text = _BOT_TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", text)
    return _BEARER_RE.sub("Bearer [REDACTED]", text).translate(_CONTROLS)


def contains_bot_token(text: str) -> bool:
    return bool(_BOT_PATH_RE.search(text) or _BOT_TOKEN_RE.search(text))


def _exception_contains_token(record: logging.LogRecord) -> bool:
    for cached in (record.exc_text, record.stack_info):
        if cached is not None and (
            type(cached) is not str or contains_bot_token(cached)
        ):
            return True
    exc_info = record.exc_info
    if not exc_info:
        return False
    try:
        if isinstance(exc_info, tuple) and len(exc_info) == 3:
            formatted = "".join(
                traceback.format_exception(exc_info[0], exc_info[1], exc_info[2])
            )
        elif isinstance(exc_info, BaseException):
            formatted = "".join(traceback.format_exception(exc_info))
        else:
            return True
    except Exception:
        return True
    return "<exception str() failed>" in formatted or contains_bot_token(formatted)


class HttpxTokenDropFilter(logging.Filter):
    """Drop HTTPX/HTTPCore log records containing Telegram bot tokens."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return False
        if contains_bot_token(msg):
            return False
        return not _exception_contains_token(record)


def _valid_p5_str(key: str, val: str) -> bool:
    if key in {"event_id", "job_id", "attempt_id"}:
        return bool(_UUID_RE.fullmatch(val))
    if key == "attempt_number":
        return bool(_POS_INT_RE.fullmatch(val))
    if key == "category":
        return val in _CATS
    if key == "outcome":
        return val in _OUTCOMES
    if key == "outcome_code":
        return valid_machine_code(val) is not None
    return key == "next_retry_at" and bool(_UTC_RE.fullmatch(val))


def _is_consumer_message(msg: str) -> bool:
    parts = msg.split(" ")
    if not (1 <= len(parts) <= 2) or not parts[0].startswith(_CONSUMER_PREFIX):
        return False
    if parts[0].removeprefix(_CONSUMER_PREFIX) not in _CONSUMER_EVENTS:
        return False
    if len(parts) == 1:
        return True
    return (
        parts[1].startswith("outcome_code=")
        and valid_machine_code(parts[1][13:]) is not None
    )


def _has_exception_arg(record: logging.LogRecord) -> bool:
    if isinstance(record.msg, BaseException):
        return True
    args = record.args
    if isinstance(args, Mapping):
        return any(isinstance(val, BaseException) for val in args.values())
    if isinstance(args, tuple):
        return any(isinstance(arg, BaseException) for arg in args)
    return isinstance(args, BaseException)


def is_allowlisted_message(msg: str) -> bool:
    if msg in {"", REDACTED_LOG_MESSAGE} or _is_consumer_message(msg):
        return True
    return all(
        "=" in tok and _valid_p5_str(*tok.split("=", 1)) for tok in msg.split(" ")
    )


def is_notification_logger_name(name: str) -> bool:
    return name == "notification" or name.startswith("notification.")


def _scrub_extras(record: logging.LogRecord) -> None:
    for key in list(record.__dict__):
        val = record.__dict__[key]
        bad_p5 = (
            key in _P5_KEYS
            and key != "correlation_id"
            and not (
                (type(val) is int and val > 0)
                if key == "attempt_number"
                else (type(val) is str and _valid_p5_str(key, val))
            )
        )
        if key not in _ALLOWED_ATTRS or bad_p5:
            del record.__dict__[key]


def sanitize_record(record: logging.LogRecord, fallback_corr: str) -> None:
    existing = getattr(record, "correlation_id", None)
    record.correlation_id = valid_machine_code(existing) or fallback_corr
    _scrub_extras(record)
    record.exc_info = record.exc_text = record.stack_info = None
    if _has_exception_arg(record):
        record.msg = REDACTED_LOG_MESSAGE
        record.args = ()
        return
    try:
        message = sanitize_text(record.getMessage())
    except Exception:
        message = REDACTED_LOG_MESSAGE
    record.msg = message if is_allowlisted_message(message) else REDACTED_LOG_MESSAGE
    record.args = ()


class _NotificationSanitizingMixin:
    pass


def install_notification_logger_class(
    sanitize_fn: Callable[[logging.LogRecord], None],
) -> None:
    base: Any = logging.getLoggerClass()
    if issubclass(base, _NotificationSanitizingMixin):
        return

    def _handle(self: logging.Logger, record: logging.LogRecord) -> None:
        if is_notification_logger_name(record.name):
            sanitize_fn(record)
        base.handle(self, record)

    cls = type(
        "_NotificationLogger", (_NotificationSanitizingMixin, base), {"handle": _handle}
    )
    logging.setLoggerClass(cls)
