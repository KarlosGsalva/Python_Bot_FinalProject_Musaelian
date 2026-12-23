"""Sanitized forward-delivery operational logging for Marketplace outbox relay."""

import logging
import re
from contextlib import suppress
from uuid import UUID

from marketplace.http.logging import bind_correlation_id, reset_correlation_id
from marketplace.outbox.domain import OutboxEvent

_LOGGER = logging.getLogger("marketplace.outbox.relay")
_CORR_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_ERROR_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_EVENT_TYPES = frozenset(
    {
        "listing.moderation.approved.v1",
        "listing.moderation.rejected.v1",
        "listing.availability.changed.v1",
    }
)
_OUTCOMES = frozenset(
    {
        "published",
        "broker_accepted_stale_fenced",
        "unroutable",
        "unknown",
        "retry_stale_fenced",
        "lease_expired_before_publish",
    }
)
_WARN_OUTCOMES = frozenset(
    {
        "broker_accepted_stale_fenced",
        "unroutable",
        "unknown",
        "retry_stale_fenced",
        "lease_expired_before_publish",
    }
)


def _safe_correlation_id(raw: object) -> str:
    if type(raw) is str and _CORR_RE.fullmatch(raw):
        return raw
    return "-"


def _safe_event_type(raw: object) -> str:
    if type(raw) is str and raw in _EVENT_TYPES:
        return raw
    return "unknown_event_type"


def _safe_error_code(raw: object) -> str | None:
    if type(raw) is str and _ERROR_CODE_RE.fullmatch(raw):
        return raw
    return None


def log_relay_outcome(
    event: OutboxEvent, *, outcome: str, error_code: str | None = None
) -> None:
    """Emit one sanitized relay outcome record bound to the event correlation ID."""
    if outcome not in _OUTCOMES:
        return
    with suppress(Exception):
        event_id = event.event_id.value
        if type(event_id) is not UUID:
            return
        fields: dict[str, str | int] = {
            "event_id": str(event_id),
            "event_type": _safe_event_type(event.event_type),
            "outcome": outcome,
            "publish_attempts": event.publish_attempts,
        }
        safe_code = _safe_error_code(error_code)
        if safe_code is not None:
            fields["error_code"] = safe_code
        level = logging.WARNING if outcome in _WARN_OUTCOMES else logging.INFO
        msg = " ".join(f"{key}={value}" for key, value in fields.items())
        token = bind_correlation_id(_safe_correlation_id(event.correlation_id))
        try:
            _LOGGER.log(level, msg, extra=fields)
        finally:
            reset_correlation_id(token)
