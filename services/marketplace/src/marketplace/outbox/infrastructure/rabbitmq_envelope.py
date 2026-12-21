"""AMQP envelope serialization and transport protocols for Marketplace outbox."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Protocol

from aio_pika import DeliveryMode, Message

from marketplace.outbox.domain import OutboxEvent

MARKETPLACE_EVENTS_EXCHANGE = "marketplace.events"
_APP_ID = "marketplace"


class RabbitMQClosable(Protocol):
    @property
    def is_closed(self) -> bool: ...
    async def close(self) -> object: ...


class RabbitMQExchange(Protocol):
    async def publish(
        self,
        message: Message,
        routing_key: str,
        *,
        mandatory: bool = True,
        timeout: float | None = None,
    ) -> object: ...


class RabbitMQChannel(RabbitMQClosable, Protocol):
    async def get_exchange(
        self, name: str, *, ensure: bool = True
    ) -> RabbitMQExchange: ...


class RabbitMQConnection(RabbitMQClosable, Protocol):
    async def channel(
        self, *, publisher_confirms: bool = True, on_return_raises: bool = False
    ) -> RabbitMQChannel: ...


type ConnectFn = Callable[..., Awaitable[RabbitMQConnection]]


def _plain_json(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _plain_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain_json(item) for item in value]
    return value


def build_outbox_message(event: OutboxEvent) -> Message:
    body = json.dumps(
        _plain_json(event.payload), allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    return Message(
        body=body,
        delivery_mode=DeliveryMode.PERSISTENT,
        content_type="application/json",
        content_encoding="utf-8",
        message_id=str(event.event_id.value),
        correlation_id=event.correlation_id,
        type=event.event_type,
        timestamp=event.occurred_at,
        app_id=_APP_ID,
    )


async def bounded_close(resource: RabbitMQClosable | None, timeout: float) -> None:
    if resource is None or resource.is_closed:
        return
    try:
        await asyncio.wait_for(resource.close(), timeout=timeout)
    except Exception:
        pass


async def close_pair(
    conn: RabbitMQClosable | None,
    ch: RabbitMQClosable | None,
    timeout: float,
) -> None:
    cancelled: asyncio.CancelledError | None = None
    for resource in (ch, conn):
        try:
            await bounded_close(resource, timeout)
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        raise cancelled
