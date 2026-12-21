"""Check forward progress between two independently valid delivery snapshots."""

from datetime import datetime, timedelta

from notification.delivery.application.ports import ConcurrentNotificationUpdateError
from notification.delivery.domain.attempt import DeliveryAttemptRecord as Attempt
from notification.delivery.domain.lifecycle import NotificationDeliveryJob as Job
from notification.delivery.domain.policy import policy_for
from notification.delivery.domain.values import DeliveryOutcome, utc


def _ensure(valid: bool) -> None:
    if not valid:
        raise ConcurrentNotificationUpdateError("Invalid delivery update")


def validate_progression(previous: Job, updated: Job) -> None:
    """Reject changes to durable history, including the first broker acknowledgement."""
    _ensure(previous.job_id == updated.job_id)
    _ensure(
        previous.intent == updated.intent
        and previous.accepted_at == updated.accepted_at
    )
    _ensure(utc(updated.updated_at) >= utc(previous.updated_at))
    ack = updated.broker_delivery_acknowledged_at
    if previous.has_broker_delivery_acknowledgement:
        _ensure(ack == previous.broker_delivery_acknowledged_at)
    if previous.is_terminal:
        expected = previous
        if ack is not None:
            expected = previous.record_broker_delivery_acknowledgement(
                acknowledged_at=ack
            )
        _ensure(updated == expected)
        return

    _ensure(updated.attempt_count >= previous.attempt_count)
    for before, after in zip(previous.attempts, updated.attempts, strict=False):
        _validate_attempt(before, after)
    _validate_schedule(previous, updated)


def _validate_attempt(before: Attempt, after: Attempt) -> None:
    if before.outcome is DeliveryOutcome.IN_PROGRESS:
        _ensure(before.attempt_id == after.attempt_id)
        _ensure(before.attempt_number == after.attempt_number)
        _ensure(before.channel == after.channel)
        _ensure(before.destination_id == after.destination_id)
        _ensure(before.started_at == after.started_at)
    else:
        _ensure(before == after)


def _validate_schedule(previous: Job, updated: Job) -> None:
    if updated.attempt_count > previous.attempt_count:
        due = previous.next_attempt_at or previous.accepted_at
        start = updated.attempts[previous.attempt_count].started_at
        _ensure(start >= max(due, utc(previous.updated_at)))
        return

    old_count = previous.consecutive_revalidation_deferrals
    new_count = updated.consecutive_revalidation_deferrals
    if new_count > old_count:
        delays = policy_for(previous.intent.category).revalidation_deferral_delays
        _validate_deferrals(previous, updated, delays[old_count:new_count])
    if not updated.is_terminal:
        _ensure(new_count >= old_count)
        for old, new in (
            (previous.next_attempt_at, updated.next_attempt_at),
            (previous.deferral_until, updated.deferral_until),
        ):
            if old is not None:
                _ensure(new is not None and new >= old)


def _earliest_due(previous: Job, updated: Job) -> datetime:
    activity = utc(previous.updated_at)
    if previous.next_attempt_at is not None:
        return max(activity, previous.next_attempt_at)
    if not previous.attempts:
        return activity
    # The current save may also complete the previously active attempt.
    last = updated.attempts[-1]
    _ensure(last.completed_at is not None and updated.exhaustion() is None)
    return max(activity, utc(last.completed_at) + updated.retry_delay(last))


def _validate_deferrals(
    previous: Job, updated: Job, delays: tuple[timedelta, ...]
) -> None:
    try:
        recorded = _earliest_due(previous, updated) + sum(delays[:-1], timedelta())
        if updated.is_terminal:
            _ensure(
                updated.terminated_at is not None and updated.terminated_at >= recorded
            )
            return
        _ensure(utc(updated.updated_at) >= recorded)
        bound = updated.deferral_until
        _ensure(bound is not None and bound >= recorded + delays[-1])
    except OverflowError:
        raise ConcurrentNotificationUpdateError("Invalid cooldown") from None
