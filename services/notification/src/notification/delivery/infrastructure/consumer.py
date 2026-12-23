"""Durable RabbitMQ consumer polling Notification intents with bounded backoff."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import TracebackType
from typing import Self

import aio_pika

from notification.delivery.application.acceptance import (
    NotificationDeliveryAcceptanceService,
)
from notification.delivery.infrastructure import consumer_types as ct
from notification.delivery.infrastructure.consumer_disposition import (
    ClockFn,
    UoWFactory,
    process_delivery_message,
)
from notification.delivery.infrastructure.delivery_logging import warn_consumer
from notification.rabbitmq import protocols as rp
from notification.rabbitmq.settings import (
    NOTIFICATION_LISTING_MODERATION_QUEUE,
    NotificationRabbitMQSettings,
)

_LOGGER = logging.getLogger(__name__)
_DEFAULT_BACKOFF = ct.ConsumerBackoffPolicy()

type SleepFn = Callable[[float, asyncio.Event], Awaitable[None]]


class RabbitMQConsumerError(RuntimeError):
    """Sanitized lifecycle error for Notification RabbitMQ consumer use."""


class RabbitMQNotificationConsumer:
    """Sequential basic.get consumer with passive queue lookup and bounded backoff."""

    def __init__(
        self,
        settings: NotificationRabbitMQSettings,
        acceptance: NotificationDeliveryAcceptanceService,
        uow_factory: UoWFactory,
        *,
        clock: ClockFn = lambda: datetime.now(UTC),
        backoff: ct.ConsumerBackoffPolicy = _DEFAULT_BACKOFF,
        connect_fn: rp.ConnectFn = aio_pika.connect,
    ) -> None:
        if not isinstance(settings, NotificationRabbitMQSettings):
            raise TypeError("Expected NotificationRabbitMQSettings")
        if not isinstance(backoff, ct.ConsumerBackoffPolicy):
            raise TypeError("Expected ConsumerBackoffPolicy")
        self._settings = settings
        self._acceptance = acceptance
        self._uow_factory = uow_factory
        self._clock = clock
        self._backoff = backoff
        self._connect = connect_fn
        self._lock = asyncio.Lock()
        self._connection: rp.BrokerConnection | None = None
        self._channel: rp.BrokerChannel | None = None
        self._queue: rp.BrokerQueue | None = None
        self._closed = False

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(
        self,
        _et: type[BaseException] | None,
        _e: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def open(self) -> None:
        async with self._lock:
            try:
                await self._ensure_ready()
            except RabbitMQConsumerError:
                raise
            except (*ct.TRANSPORT_ERRORS, TimeoutError):
                await self._invalidate_transport()
                raise RabbitMQConsumerError("RabbitMQ consumer init failed") from None

    async def aclose(self) -> None:
        async with self._lock:
            self._closed = True
            await self._invalidate_transport()

    async def _invalidate_transport(self) -> None:
        conn, ch = self._connection, self._channel
        self._connection = self._channel = self._queue = None
        await ct.close_pair(conn, ch, self._settings.timeout_seconds)

    async def _ensure_ready(self) -> rp.BrokerQueue:
        if self._closed:
            raise RabbitMQConsumerError("RabbitMQ consumer is closed")
        if (
            self._queue
            and self._channel
            and self._connection
            and not self._channel.is_closed
            and not self._connection.is_closed
        ):
            return self._queue
        await self._invalidate_transport()
        self._connection, self._channel, self._queue = await self._open_transport()
        return self._queue

    async def _open_transport(
        self,
    ) -> tuple[rp.BrokerConnection, rp.BrokerChannel, rp.BrokerQueue]:
        timeout = self._settings.timeout_seconds
        conn = await asyncio.wait_for(
            self._connect(self._settings.rabbitmq_url, timeout=timeout), timeout=timeout
        )
        ch: rp.BrokerChannel | None = None
        try:
            ch = await asyncio.wait_for(
                conn.channel(publisher_confirms=False), timeout=timeout
            )
            queue = await asyncio.wait_for(
                ch.get_queue(NOTIFICATION_LISTING_MODERATION_QUEUE, ensure=True),
                timeout=timeout,
            )
        except BaseException:
            await ct.close_pair(conn, ch, timeout)
            raise
        return conn, ch, queue

    async def _poll_or_fail(
        self,
    ) -> rp.BrokerIncomingMessage | ct.ConsumeMessageResult | None:
        timeout = self._settings.timeout_seconds
        try:
            queue = await self._ensure_ready()
            return await asyncio.wait_for(
                queue.get(no_ack=False, fail=False, timeout=timeout), timeout=timeout
            )
        except asyncio.CancelledError:
            await self._invalidate_transport()
            raise
        except RabbitMQConsumerError:
            raise
        except (*ct.TRANSPORT_ERRORS, TimeoutError):
            await self._invalidate_transport()
            warn_consumer(
                _LOGGER,
                "notification.consumer.broker_failure outcome_code=%s",
                ct.TRANSIENT_BROKER_FAILURE,
            )
            return ct.ConsumeMessageResult(
                ct.ConsumeOutcome.TRANSIENT_FAILURE,
                outcome_code=ct.TRANSIENT_BROKER_FAILURE,
            )

    async def consume_once(self) -> ct.ConsumeMessageResult:
        async with self._lock:
            polled = await self._poll_or_fail()
            if polled is None:
                return ct.ConsumeMessageResult(ct.ConsumeOutcome.IDLE)
            if isinstance(polled, ct.ConsumeMessageResult):
                return polled
            return await process_delivery_message(
                polled,
                acceptance=self._acceptance,
                uow_factory=self._uow_factory,
                clock=self._clock,
                timeout_seconds=self._settings.timeout_seconds,
                invalidate=self._invalidate_transport,
            )

    async def run_until_stopped(
        self, *, stop_event: asyncio.Event, sleep_fn: SleepFn = ct.wait_or_stop
    ) -> None:
        failures = 0
        while not stop_event.is_set():
            result = await self.consume_once()
            if result.outcome in {
                ct.ConsumeOutcome.TRANSIENT_FAILURE,
                ct.ConsumeOutcome.AMBIGUOUS_SETTLEMENT,
            }:
                failures += 1
                await sleep_fn(self._backoff.delay_for_failure(failures), stop_event)
            elif result.outcome is ct.ConsumeOutcome.IDLE:
                failures = 0
                await sleep_fn(self._backoff.idle_poll_seconds, stop_event)
            else:
                failures = 0


__all__ = [
    "RabbitMQConsumerError",
    "RabbitMQNotificationConsumer",
    "process_delivery_message",
]
