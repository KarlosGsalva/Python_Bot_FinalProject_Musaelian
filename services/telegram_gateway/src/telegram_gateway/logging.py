"""Operational logging for the Telegram Gateway."""

import logging
import time
from contextvars import ContextVar, Token
from typing import TextIO
from uuid import uuid4

from telegram_gateway.identity.contract import GatewayContractErrorCode as Code

_CLIENT_OPERATIONS = {
    "enter",
    "grant_permissions",
    "revoke_permissions",
    "register",
    "get_profile",
    "update_profile",
    "update_legal_records",
    "record_direct_contact_disclosure",
    "list_cities",
    "create_draft",
    "list_own_drafts",
    "get_own_draft",
    "edit_draft",
    "submit_listing",
    "list_moderation_queue",
    "approve_submission",
    "reject_submission",
    "list_own_listings",
    "get_own_listing",
    "get_admin_listing_state",
    "edit_listing",
    "withdraw_submission",
    "unpublish_listing",
    "republish_listing",
    "restrict_listing",
    "unrestrict_listing",
    "search_listings",
    "get_public_listing_detail",
}
_TRACE = ContextVar[str | None]("correlation_id", default=None)
_HANDLER = "telegram_gateway.operational"
_CONTROLS = dict.fromkeys([*range(32), 127])
_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def new_correlation_id() -> str:
    return str(uuid4())


def bind_correlation_id(correlation_id: str) -> Token[str | None]:
    return _TRACE.set(correlation_id)


def reset_correlation_id(token: Token[str | None]) -> None:
    _TRACE.reset(token)


def active_correlation_id() -> str | None:
    return _TRACE.get()


def current_correlation_id() -> str:
    return active_correlation_id() or "-"


def parse_log_level(raw: str | None) -> int:
    if raw is None:
        return logging.INFO
    if raw.isascii() and raw.upper() in _LEVELS:
        return logging.getLevelNamesMapping()[raw.upper()]
    raise ValueError("GATEWAY_LOG_LEVEL")


class CorrelationIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = current_correlation_id()
        # Parent handlers see this same record.
        record.exc_info = record.exc_text = record.stack_info = None
        return True


class SanitizingFormatter(logging.Formatter):
    converter = time.gmtime

    def format(self, record: logging.LogRecord) -> str:
        timestamp = self.formatTime(record, "%Y-%m-%dT%H:%M:%SZ")
        trace = getattr(record, "correlation_id", "-")
        line = (
            f"{timestamp} {record.levelname} {record.name} "
            f"correlation_id={trace} {record.getMessage()}"
        )
        return line.translate(_CONTROLS)


def configure_gateway_logging(
    *, level: int = logging.INFO, stream: TextIO | None = None
) -> logging.Logger:
    # HTTP request URLs and aiogram's unknown-update dumps can contain private data.
    for name in ("httpx", "httpcore", "aiogram.event"):
        logger = logging.getLogger(name)
        logger.setLevel(max(logger.level, logging.WARNING))
    logger = logging.getLogger("telegram_gateway")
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


def _emit(
    name: str, level: int, failure_type: str | None, **fields: str | float
) -> None:
    if failure_type and failure_type.isidentifier():
        fields["failure_type"] = failure_type
    message = " ".join(f"{key}={value}" for key, value in fields.items())
    logging.getLogger(name).log(level, message, extra=fields)


def log_update_outcome(
    *,
    update_type: str,
    status: str,
    duration_ms: float,
    failure_type: str | None = None,
) -> None:
    if status not in {"handled", "ignored", "error"}:
        return
    if update_type not in {"message", "callback_query", "other"}:
        update_type = "other"
    error = status == "error"
    _emit(
        "telegram_gateway.bot.updates",
        logging.ERROR if error else logging.INFO,
        failure_type if error else None,
        update_type=update_type,
        status=status,
        duration_ms=round(duration_ms, 3),
    )


def log_client_error(
    *, operation: str, error_code: str, failure_type: str | None = None
) -> None:
    if operation not in _CLIENT_OPERATIONS or error_code not in Code:
        return
    error = error_code in {"UNAUTHORIZED_SERVICE", "INVALID_RESPONSE"}
    _emit(
        "telegram_gateway.identity.client",
        logging.ERROR if error else logging.WARNING,
        failure_type,
        operation=operation,
        error_code=error_code,
    )
