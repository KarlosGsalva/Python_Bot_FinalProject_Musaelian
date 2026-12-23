"""Sanitized P5 lifecycle logging helpers for Notification consumer and worker."""

import logging
from collections.abc import Generator
from contextlib import contextmanager, suppress
from datetime import datetime

from notification import log_sanitization as ls
from notification import logging as ntf_logging
from notification.delivery.application.worker_outcomes import (
    ProcessDeliveryResult as Result,
)
from notification.delivery.application.worker_outcomes import WorkerOutcomeKind as Kind
from notification.delivery.domain import values as v
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.domain.values import DeliveryOutcome as Outcome

_Event = ntf_logging.NotificationLogEvent
_EXHAUSTION_REASONS = frozenset(
    {
        "RETRY_BUDGET_EXHAUSTED",
        "UNKNOWN_OUTCOME_BUDGET_EXHAUSTED",
        "REVALIDATION_UNAVAILABLE_EXHAUSTED",
    }
)


def warn_consumer(logger: logging.Logger, message: str, *args: object) -> None:
    """Emit a consumer warning without allowing logging errors to alter settlement."""
    with suppress(Exception):
        logger.warning(message, *args)


@contextmanager
def correlation_scope(correlation_id: str | None) -> Generator[None]:
    """Bind validated correlation ID (or '-') for the active message without leakage."""
    safe = ls.valid_machine_code(correlation_id) or "-"
    token = ntf_logging.bind_correlation_id(safe)
    try:
        yield
    finally:
        ntf_logging.reset_correlation_id(token)


def _emit(
    event: ntf_logging.NotificationLogEvent,
    job: Job,
    *,
    outcome: Outcome | None = None,
    outcome_code: str | None = None,
    attempt_id: v.DeliveryAttemptId | None = None,
    attempt_number: int | None = None,
    next_retry_at: datetime | None = None,
) -> None:
    ntf_logging.log_delivery_event(
        event,
        correlation_id=job.intent.correlation_id or "",
        event_id=job.intent.source_event_id,
        job_id=job.job_id,
        attempt_id=attempt_id,
        attempt_number=attempt_number,
        category=job.intent.category,
        outcome=outcome,
        outcome_code=outcome_code,
        next_retry_at=next_retry_at,
    )


def log_consumer_acceptance(job: Job, *, created: bool) -> None:
    """Emit LOGICAL_ACCEPTED or DUPLICATE_EVENT_PREVENTED after durable commit."""
    with suppress(Exception):
        event = _Event.LOGICAL_ACCEPTED if created else _Event.DUPLICATE_EVENT_PREVENTED
        _emit(event, job, outcome=job.status)


def _log_deferred(result: Result) -> None:
    job = result.job
    code, retry = result.revalidation_failure_code, result.next_attempt_at
    _emit(
        _Event.REVALIDATION_FAILED,
        job,
        outcome=job.status,
        outcome_code=code,
        next_retry_at=retry,
    )
    if result.requires_operational_escalation:
        _emit(
            _Event.OPERATIONAL_ESCALATION,
            job,
            outcome=job.status,
            outcome_code=code,
            next_retry_at=retry,
        )


def _log_unknown_scheduled(result: Result, *, recovered_interrupted: bool) -> None:
    att = result.attempt
    if att is None:
        return
    if recovered_interrupted:
        _emit(
            _Event.TELEGRAM_UNKNOWN_OUTCOME,
            result.job,
            outcome=Outcome.UNKNOWN,
            outcome_code=att.outcome_code,
            attempt_id=att.attempt_id,
            attempt_number=att.attempt_number,
            next_retry_at=result.next_attempt_at,
        )
    _emit(
        _Event.AMBIGUOUS_RETRY_AUTHORIZED,
        result.job,
        outcome=Outcome.UNKNOWN,
        outcome_code=att.outcome_code,
        attempt_id=att.attempt_id,
        attempt_number=att.attempt_number,
        next_retry_at=result.next_attempt_at,
    )


def _log_terminal_revalidation(result: Result) -> None:
    code = result.revalidation_failure_code
    if code is None:
        return
    _emit(
        _Event.REVALIDATION_FAILED,
        result.job,
        outcome=Outcome.TERMINAL_FAILURE,
        outcome_code=code,
    )
    if result.requires_operational_escalation:
        _emit(
            _Event.OPERATIONAL_ESCALATION,
            result.job,
            outcome=Outcome.TERMINAL_FAILURE,
            outcome_code=code,
        )


def _log_terminal(result: Result, *, recovered_interrupted: bool) -> None:
    job, att = result.job, result.attempt
    aid = att.attempt_id if att is not None else None
    anum = att.attempt_number if att is not None else None
    if recovered_interrupted and att is not None:
        _emit(
            _Event.TELEGRAM_UNKNOWN_OUTCOME,
            job,
            outcome=Outcome.UNKNOWN,
            outcome_code=att.outcome_code,
            attempt_id=aid,
            attempt_number=anum,
        )
    _log_terminal_revalidation(result)
    reason = job.terminal_reason_code
    event = (
        _Event.DELIVERY_EXPIRED
        if reason == "DELIVERY_EXPIRED"
        else (_Event.RETRY_BUDGET_EXHAUSTED if reason in _EXHAUSTION_REASONS else None)
    )
    if event is not None:
        _emit(
            event,
            job,
            outcome=Outcome.TERMINAL_FAILURE,
            outcome_code=reason,
            attempt_id=aid,
            attempt_number=anum,
        )


def log_worker_result(result: Result, *, recovered_interrupted: bool = False) -> None:
    """Emit post-commit worker/recovery P5 events without duplicating transport logs."""
    with suppress(Exception):
        kind = result.kind
        if kind is Kind.SUPPRESSED:
            _emit(
                _Event.REVALIDATION_SUPPRESSED,
                result.job,
                outcome=Outcome.SUPPRESSED,
                outcome_code=result.job.terminal_reason_code,
            )
        elif kind is Kind.DEFERRED:
            _log_deferred(result)
        elif kind is Kind.UNKNOWN_SCHEDULED:
            _log_unknown_scheduled(result, recovered_interrupted=recovered_interrupted)
        elif kind is Kind.TERMINAL_FAILURE:
            _log_terminal(result, recovered_interrupted=recovered_interrupted)
