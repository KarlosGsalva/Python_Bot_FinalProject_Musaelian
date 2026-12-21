"""Reliable RabbitMQ outbox publisher using confirms and mandatory routing."""

import asyncio
from types import TracebackType
from typing import Self

import aio_pika
from aio_pika import Message
from aio_pika.exceptions import (
    AMQPError,
    ChannelInvalidStateError,
    DeliveryError,
    PublishError,
)
from aiormq.exceptions import ChannelAccessRefused
from pamqp.commands import Basic

from marketplace.outbox.application import OutboxPublisher, PublishResult
from marketplace.outbox.domain import OutboxEvent, OutboxStatus, OutboxValidationError
from marketplace.outbox.infrastructure.rabbitmq_envelope import (
    MARKETPLACE_EVENTS_EXCHANGE,
    ConnectFn,
    RabbitMQChannel,
    RabbitMQConnection,
    RabbitMQExchange,
    build_outbox_message,
    close_pair,
)
from marketplace.rabbitmq.settings import MarketplaceRabbitMQSettings

_TRANSPORT_ERRORS = (ChannelInvalidStateError, AMQPError, ConnectionError, OSError)


class RabbitMQPublisherError(RuntimeError):
    """Sanitized lifecycle error for RabbitMQ publisher startup or closed use."""


class RabbitMQOutboxPublisher(OutboxPublisher):
    """Publish pending Marketplace outbox events to the approved topic exchange."""

    def __init__(
        self,
        settings: MarketplaceRabbitMQSettings,
        *,
        connect_fn: ConnectFn = aio_pika.connect,
    ) -> None:
        if not isinstance(settings, MarketplaceRabbitMQSettings):
            raise TypeError("settings must be a MarketplaceRabbitMQSettings instance")
        self._settings = settings
        self._connect = connect_fn
        self._lock = asyncio.Lock()
        self._connection: RabbitMQConnection | None = None
        self._channel: RabbitMQChannel | None = None
        self._exchange: RabbitMQExchange | None = None
        self._closed = False

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def open(self) -> None:
        async with self._lock:
            try:
                await self._ensure_ready()
            except (*_TRANSPORT_ERRORS, TimeoutError):
                raise RabbitMQPublisherError(
                    "Failed to initialize RabbitMQ publisher"
                ) from None

    async def aclose(self) -> None:
        async with self._lock:
            self._closed = True
            await self._invalidate_transport()

    async def publish(self, event: OutboxEvent) -> PublishResult:
        if (
            not isinstance(event, OutboxEvent)
            or event.status is not OutboxStatus.PENDING
        ):
            raise OutboxValidationError("Publishing requires a PENDING OutboxEvent")
        message = build_outbox_message(event)
        async with self._lock:
            if self._closed:
                raise RabbitMQPublisherError("RabbitMQ publisher is closed")
            ready = await self._ready_for_publish()
            if isinstance(ready, PublishResult):
                return ready
            return await self._publish_once(ready, message, event.routing_key)

    async def _invalidate_transport(self, *, suppress_cancel: bool = False) -> None:
        conn, ch = self._connection, self._channel
        self._connection = self._channel = self._exchange = None
        try:
            await close_pair(conn, ch, self._settings.timeout_seconds)
        except asyncio.CancelledError:
            if not suppress_cancel:
                raise

    async def _ensure_ready(self) -> RabbitMQExchange:
        if self._closed:
            raise RabbitMQPublisherError("RabbitMQ publisher is closed")
        ready = (
            self._exchange is not None
            and self._channel is not None
            and self._connection is not None
            and not self._channel.is_closed
            and not self._connection.is_closed
        )
        if ready and self._exchange is not None:
            return self._exchange
        await self._invalidate_transport()
        conn, ch, exchange = await self._open_transport()
        self._connection, self._channel, self._exchange = conn, ch, exchange
        return exchange

    async def _open_transport(
        self,
    ) -> tuple[RabbitMQConnection, RabbitMQChannel, RabbitMQExchange]:
        timeout = self._settings.timeout_seconds
        conn = await asyncio.wait_for(
            self._connect(self._settings.rabbitmq_url, timeout=timeout), timeout=timeout
        )
        ch: RabbitMQChannel | None = None
        try:
            ch = await asyncio.wait_for(
                conn.channel(publisher_confirms=True, on_return_raises=True),
                timeout=timeout,
            )
            exchange = await asyncio.wait_for(
                ch.get_exchange(MARKETPLACE_EVENTS_EXCHANGE, ensure=True),
                timeout=timeout,
            )
        except BaseException:
            await close_pair(conn, ch, timeout)
            raise
        return conn, ch, exchange

    async def _ready_for_publish(self) -> RabbitMQExchange | PublishResult:
        try:
            return await self._ensure_ready()
        except ChannelAccessRefused:
            await self._invalidate_transport()
            return PublishResult.unknown("BROKER_ACCESS_REFUSED")
        except (*_TRANSPORT_ERRORS, TimeoutError):
            await self._invalidate_transport()
            return PublishResult.unknown("BROKER_UNAVAILABLE")

    async def _publish_once(
        self, exchange: RabbitMQExchange, message: Message, routing_key: str
    ) -> PublishResult:
        timeout = self._settings.timeout_seconds
        try:
            confirmation = await asyncio.wait_for(
                exchange.publish(
                    message, routing_key=routing_key, mandatory=True, timeout=timeout
                ),
                timeout=timeout,
            )
        except PublishError:
            return PublishResult.unroutable()
        except DeliveryError:
            return PublishResult.unknown("BROKER_NACKED")
        except ChannelAccessRefused:
            await self._invalidate_transport()
            return PublishResult.unknown("BROKER_ACCESS_REFUSED")
        except TimeoutError:
            await self._invalidate_transport()
            return PublishResult.unknown("BROKER_CONFIRM_TIMEOUT")
        except _TRANSPORT_ERRORS:
            await self._invalidate_transport()
            return PublishResult.unknown("BROKER_UNAVAILABLE")
        except asyncio.CancelledError:
            await self._invalidate_transport(suppress_cancel=True)
            raise
        return await self._classify_confirmation(confirmation)

    async def _classify_confirmation(self, confirmation: object) -> PublishResult:
        if isinstance(confirmation, Basic.Ack):
            return PublishResult.accepted()
        await self._invalidate_transport()
        if confirmation is None:
            return PublishResult.unknown("BROKER_CONFIRM_MISSING")
        return PublishResult.unknown("BROKER_CONFIRM_UNEXPECTED")
