"""Sanitized operational logging for the Marketplace HTTP process."""

import logging
import time
from contextvars import ContextVar, Token
from typing import TextIO

_CORRELATION_ID = ContextVar[str | None]("correlation_id", default=None)
_CONTROLS = dict.fromkeys([*range(32), 127])
_HANDLER = "marketplace.http.operational"
_METHODS = {
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "HEAD",
    "OPTIONS",
    "TRACE",
    "CONNECT",
}
_STATUS_LEVELS = {
    401: logging.WARNING,
    403: logging.WARNING,
    429: logging.WARNING,
    500: logging.ERROR,
    503: logging.WARNING,
}

_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


def parse_log_level(raw: str | None) -> int:
    if raw is None:
        return logging.INFO
    if raw.isascii() and raw.upper() in _LEVELS:
        return _LEVELS[raw.upper()]
    raise ValueError("MARKETPLACE_LOG_LEVEL")


def bind_correlation_id(correlation_id: str) -> Token[str | None]:
    return _CORRELATION_ID.set(correlation_id)


def reset_correlation_id(token: Token[str | None]) -> None:
    _CORRELATION_ID.reset(token)


def current_correlation_id() -> str:
    return _CORRELATION_ID.get() or "-"


def request_correlation_id() -> str | None:
    return _CORRELATION_ID.get()


class CorrelationIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = current_correlation_id()
        # Parent handlers receive this same record after the Marketplace handler.
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


class SanitizingFormatter(logging.Formatter):
    converter = time.gmtime

    def format(self, record: logging.LogRecord) -> str:
        # Select fields explicitly so cached exception text and stacks stay out.
        timestamp = self.formatTime(record, "%Y-%m-%dT%H:%M:%SZ")
        trace = getattr(record, "correlation_id", "-")
        line = (
            f"{timestamp} {record.levelname} {record.name} "
            f"correlation_id={trace} {record.getMessage()}"
        )
        return line.translate(_CONTROLS)


def configure_http_logging(
    *, level: int = logging.INFO, stream: TextIO | None = None
) -> logging.Logger:
    # Uvicorn's duplicate access line would expose the raw path and query.
    logging.getLogger("uvicorn.access").disabled = True
    logger = logging.getLogger("marketplace")
    logger.setLevel(level)
    logger.propagate = True
    for previous in logger.handlers.copy():
        if previous.name == _HANDLER:
            logger.removeHandler(previous)
            previous.close()
    handler = logging.StreamHandler(stream)
    handler.name = _HANDLER
    handler.addFilter(CorrelationIdFilter())
    handler.setFormatter(SanitizingFormatter())
    logger.addHandler(handler)
    return logger


def log_http_outcome(
    *,
    method: str,
    route: str,
    status_code: int,
    caller: str,
    error_code: str | None,
    duration_ms: float,
    failure_type: str | None = None,
) -> None:
    """Log the router's template and stable boundary codes only."""
    fields = {
        "method": method if method in _METHODS else "OTHER",
        "route": route,
        "status_code": status_code,
        "caller": caller,
        "error_code": error_code or "none",
        "duration_ms": round(duration_ms, 3),
    }
    if status_code in (500, 503) and failure_type:
        fields["failure_type"] = failure_type
    message = " ".join(f"{key}={value}" for key, value in fields.items())
    logging.getLogger("marketplace.http.access").log(
        _STATUS_LEVELS.get(status_code, logging.INFO), message, extra=fields
    )
