"""Outcome types, backoff policy, and shielded cleanup for RabbitMQ consumer."""

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum

from aio_pika.exceptions import AMQPError, ChannelInvalidStateError

from notification.delivery.domain import values as v
from notification.rabbitmq.protocols import BrokerClosable

TRANSPORT_ERRORS = (
    ChannelInvalidStateError,
    AMQPError,
    ConnectionError,
    OSError,
    EOFError,
    StopAsyncIteration,
    RuntimeError,
)

type InvalidateFn = Callable[[], Awaitable[None]]

CONFLICTING_NOTIFICATION_INTENT = "CONFLICTING_NOTIFICATION_INTENT"
AMBIGUOUS_BROKER_ACK = "AMBIGUOUS_BROKER_ACK"
AMBIGUOUS_SETTLEMENT_FAILURE = "AMBIGUOUS_SETTLEMENT_FAILURE"
TRANSIENT_STORAGE_FAILURE = "TRANSIENT_STORAGE_FAILURE"
TRANSIENT_BROKER_FAILURE = "TRANSIENT_BROKER_FAILURE"


class ConsumeOutcome(StrEnum):
    IDLE = "idle"
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    PERMANENTLY_REJECTED = "permanently_rejected"
    TRANSIENT_FAILURE = "transient_failure"
    AMBIGUOUS_SETTLEMENT = "ambiguous_settlement"


def _validate_non_delivery_result(result: ConsumeMessageResult) -> None:
    v.require_machine_code(result.outcome_code)
    if (
        result.outcome is ConsumeOutcome.AMBIGUOUS_SETTLEMENT
        and result.job_id is not None
    ):
        v.require(
            type(result.job_id) is v.NotificationJobId
            and type(result.created) is bool
            and result.broker_ack_recorded is False
        )
        return
    v.require(
        result.job_id is None
        and result.created is None
        and result.broker_ack_recorded is None
    )


@dataclass(frozen=True, slots=True)
class ConsumeMessageResult:
    outcome: ConsumeOutcome
    outcome_code: str | None = None
    job_id: v.NotificationJobId | None = None
    created: bool | None = None
    broker_ack_recorded: bool | None = None

    def __post_init__(self) -> None:
        v.require_type(self.outcome, ConsumeOutcome)
        if self.outcome is ConsumeOutcome.IDLE:
            v.require(
                self.outcome_code is None
                and self.job_id is None
                and self.created is None
                and self.broker_ack_recorded is None
            )
            return
        if self.outcome in {ConsumeOutcome.ACCEPTED, ConsumeOutcome.DUPLICATE}:
            v.require(
                self.outcome_code is None
                and type(self.job_id) is v.NotificationJobId
                and self.created is (self.outcome is ConsumeOutcome.ACCEPTED)
                and type(self.broker_ack_recorded) is bool
            )
            return
        _validate_non_delivery_result(self)


def _positive_finite(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Backoff values must be positive finite numbers")
    try:
        result = float(value)
    except OverflowError:
        raise ValueError("Backoff values must be positive finite numbers") from None
    if not math.isfinite(result) or result <= 0.0:
        raise ValueError("Backoff values must be positive finite numbers")
    return result


@dataclass(frozen=True, slots=True)
class ConsumerBackoffPolicy:
    idle_poll_seconds: float = 1.0
    initial_backoff_seconds: float = 1.0
    max_backoff_seconds: float = 30.0

    def __post_init__(self) -> None:
        idle = _positive_finite(self.idle_poll_seconds)
        initial = _positive_finite(self.initial_backoff_seconds)
        maximum = _positive_finite(self.max_backoff_seconds)
        if initial > maximum:
            raise ValueError(
                "initial_backoff_seconds cannot exceed max_backoff_seconds"
            )
        object.__setattr__(self, "idle_poll_seconds", idle)
        object.__setattr__(self, "initial_backoff_seconds", initial)
        object.__setattr__(self, "max_backoff_seconds", maximum)

    def delay_for_failure(self, consecutive_failures: int) -> float:
        if type(consecutive_failures) is not int or consecutive_failures < 1:
            raise ValueError("consecutive_failures must be a positive integer")
        exp = min(consecutive_failures - 1, 30)
        return min(self.initial_backoff_seconds * (2**exp), self.max_backoff_seconds)


async def wait_or_stop(delay: float, stop_event: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=delay)
    except TimeoutError:
        return


async def _shielded_close(
    resource: BrokerClosable | None, timeout: float
) -> asyncio.CancelledError | None:
    if resource is None or resource.is_closed:
        return None
    try:
        coro = asyncio.wait_for(resource.close(), timeout=timeout)
    except Exception:
        return None
    task = asyncio.create_task(coro)
    current = asyncio.current_task()
    caller_cancel: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if not task.cancelled() or (
                current is not None and current.cancelling() > 0
            ):
                caller_cancel = exc
        except Exception:
            break
    if not task.cancelled():
        task.exception()
    return caller_cancel


async def close_pair(
    conn: BrokerClosable | None, ch: BrokerClosable | None, timeout: float
) -> None:
    cancelled: asyncio.CancelledError | None = None
    for resource in (ch, conn):
        step = await _shielded_close(resource, timeout)
        if step is not None and cancelled is None:
            cancelled = step
    if cancelled is not None:
        raise cancelled


def invalidate_once(invalidate: InvalidateFn) -> InvalidateFn:
    called = False

    async def run() -> None:
        nonlocal called
        if not called:
            called = True
            await invalidate()

    return run


async def settle_action(
    action: Awaitable[object], timeout: float, invalidate: InvalidateFn
) -> bool:
    try:
        await asyncio.wait_for(action, timeout=timeout)
    except Exception:
        await invalidate()
        return False
    return True
