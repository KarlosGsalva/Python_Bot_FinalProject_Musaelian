"""Minimal configurable standard-library sanitized logging for Notification."""

import logging
import time
from contextlib import suppress
from contextvars import ContextVar, Token
from datetime import datetime
from enum import StrEnum
from typing import TextIO

from notification import log_sanitization as ls
from notification.delivery.domain import values as v

NOTIFICATION_LOG_LEVEL_VAR = "NOTIFICATION_LOG_LEVEL"
_HANDLER_NAME = "notification.operational"
_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_TRACE = ContextVar[str | None]("notification_correlation_id", default=None)
_WARN_NAMES = (
    "revalidation_failed telegram_recoverable_failure telegram_unknown_outcome "
    "telegram_terminal_failure ambiguous_retry_authorized "
    "retry_budget_exhausted delivery_expired".split()
)
_EVENT_LEVELS = {
    **dict.fromkeys(_WARN_NAMES, logging.WARNING),
    "operational_escalation": logging.ERROR,
}


class NotificationLogEvent(StrEnum):
    LOGICAL_ACCEPTED = "logical_accepted"
    DUPLICATE_EVENT_PREVENTED = "duplicate_event_prevented"
    REVALIDATION_FAILED = "revalidation_failed"
    REVALIDATION_SUPPRESSED = "revalidation_suppressed"
    TELEGRAM_SEND_THROTTLED = "telegram_send_throttled"
    TELEGRAM_ATTEMPT_STARTED = "telegram_attempt_started"
    TELEGRAM_ACKNOWLEDGED = "telegram_acknowledged"
    TELEGRAM_RECOVERABLE_FAILURE = "telegram_recoverable_failure"
    TELEGRAM_UNKNOWN_OUTCOME = "telegram_unknown_outcome"
    TELEGRAM_TERMINAL_FAILURE = "telegram_terminal_failure"
    AMBIGUOUS_RETRY_AUTHORIZED = "ambiguous_retry_authorized"
    RETRY_BUDGET_EXHAUSTED = "retry_budget_exhausted"
    DELIVERY_EXPIRED = "delivery_expired"
    OPERATIONAL_ESCALATION = "operational_escalation"


def parse_log_level(raw: str | None) -> int:
    if raw is None:
        return logging.INFO
    if type(raw) is str and raw.isascii() and raw.upper() in _LEVELS:
        return logging.getLevelNamesMapping()[raw.upper()]
    raise ValueError(NOTIFICATION_LOG_LEVEL_VAR)


def bind_correlation_id(correlation_id: str) -> Token[str | None]:
    v.require_machine_code(correlation_id)
    return _TRACE.set(correlation_id)


def reset_correlation_id(token: Token[str | None]) -> None:
    _TRACE.reset(token)


def active_correlation_id() -> str | None:
    return _TRACE.get()


def current_correlation_id() -> str:
    return _TRACE.get() or "-"


class NotificationSanitizingFilter(logging.Filter):
    """Enforce P5 allowlist and scrub secrets/extras/tracebacks before emission."""

    def filter(self, record: logging.LogRecord) -> bool:
        if ls.is_notification_logger_name(record.name):
            ls.sanitize_record(record, current_correlation_id())
        return True


class SanitizingFormatter(logging.Formatter):
    converter = time.gmtime

    def format(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, "%Y-%m-%dT%H:%M:%SZ")
        trace = ls.valid_machine_code(getattr(record, "correlation_id", None)) or "-"
        body = ls.sanitize_text(record.getMessage())
        prefix = f"{ts} {record.levelname} {record.name} correlation_id={trace}"
        return ls.sanitize_text(f"{prefix} {body}") if body else prefix


def _protect_existing(flt: NotificationSanitizingFilter) -> None:
    for name, obj in list(logging.root.manager.loggerDict.items()):
        if isinstance(obj, logging.Logger) and ls.is_notification_logger_name(name):
            for target in (obj, *obj.handlers):
                if not any(
                    isinstance(f, NotificationSanitizingFilter) for f in target.filters
                ):
                    target.addFilter(flt)


_HTTPX_LOGGERS = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
)


def protect_httpx_logging() -> None:
    """Clamp HTTPX/HTTPCore loggers and filter token-bearing records at logger level."""
    targets = [logging.getLogger(name) for name in _HTTPX_LOGGERS]
    for name, obj in list(logging.root.manager.loggerDict.items()):
        if isinstance(obj, logging.Logger) and name.startswith(("httpx.", "httpcore.")):
            if obj not in targets:
                targets.append(obj)
    for ext in targets:
        if ext.name in ("httpx", "httpcore") or (
            ext.level != logging.NOTSET and ext.level < logging.WARNING
        ):
            ext.setLevel(max(ext.level, logging.WARNING))
        if not any(isinstance(f, ls.HttpxTokenDropFilter) for f in ext.filters):
            ext.addFilter(ls.HttpxTokenDropFilter())


def configure_notification_logging(
    *, level: int = logging.INFO, stream: TextIO | None = None
) -> logging.Logger:
    protect_httpx_logging()
    ls.install_notification_logger_class(
        lambda rec: ls.sanitize_record(rec, current_correlation_id())
    )
    flt = NotificationSanitizingFilter()
    logger = logging.getLogger("notification")
    logger.setLevel(level)
    logger.propagate = True
    for prev in logger.handlers.copy():
        if prev.name == _HANDLER_NAME:
            logger.removeHandler(prev)
            prev.close()
    _protect_existing(flt)
    handler = logging.StreamHandler(stream)
    handler.name = _HANDLER_NAME
    handler.addFilter(flt)
    handler.setFormatter(SanitizingFormatter())
    logger.handlers.insert(0, handler)
    return logger


def _collect_fields(raw: dict[str, object]) -> dict[str, str | int]:
    out: dict[str, str | int] = {}
    if type(eid := raw["event_id"]) is v.SourceEventId:
        out["event_id"] = str(eid.value)
    if type(jid := raw["job_id"]) is v.NotificationJobId:
        out["job_id"] = str(jid.value)
    if type(aid := raw["attempt_id"]) is v.DeliveryAttemptId:
        out["attempt_id"] = str(aid.value)
    if type(num := raw["attempt_number"]) is int and num > 0:
        out["attempt_number"] = num
    if type(cat := raw["category"]) is v.NotificationCategory:
        out["category"] = cat.value
    if type(res := raw["outcome"]) is v.DeliveryOutcome:
        out["outcome"] = res.value
    if (code := ls.valid_machine_code(raw["outcome_code"])) is not None:
        out["outcome_code"] = code
    if type(retry := raw["next_retry_at"]) is datetime:
        with suppress(v.NotificationValidationError):
            out["next_retry_at"] = v.utc(retry).strftime("%Y-%m-%dT%H:%M:%SZ")
    return out


def log_delivery_event(
    event: NotificationLogEvent,
    *,
    correlation_id: str | None = None,
    event_id: v.SourceEventId | None = None,
    job_id: v.NotificationJobId | None = None,
    attempt_id: v.DeliveryAttemptId | None = None,
    attempt_number: int | None = None,
    category: v.NotificationCategory | None = None,
    outcome: v.DeliveryOutcome | None = None,
    outcome_code: str | None = None,
    next_retry_at: datetime | None = None,
) -> None:
    if type(event) is not NotificationLogEvent:
        return
    fields = _collect_fields(locals())
    corr = (
        current_correlation_id()
        if correlation_id is None
        else (ls.valid_machine_code(correlation_id) or "-")
    )
    level = _EVENT_LEVELS.get(event.value, logging.INFO)
    msg = " ".join(f"{k}={val}" for k, val in fields.items())
    with suppress(Exception):
        logging.getLogger(f"notification.delivery.{event.value}").log(
            level, msg, extra={"correlation_id": corr, **fields}
        )
