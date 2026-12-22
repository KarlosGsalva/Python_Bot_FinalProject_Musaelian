"""Shared AMQP transport protocols for Notification RabbitMQ infrastructure."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Literal, Protocol


class BrokerClosable(Protocol):
    @property
    def is_closed(self) -> bool: ...
    def close(self) -> Awaitable[object]: ...


class BrokerEnvelopeMessage(Protocol):
    @property
    def body(self) -> bytes: ...
    @property
    def exchange(self) -> str | None: ...
    @property
    def routing_key(self) -> str | None: ...
    @property
    def content_type(self) -> str | None: ...
    @property
    def content_encoding(self) -> str | None: ...
    @property
    def message_id(self) -> str | None: ...
    @property
    def correlation_id(self) -> str | None: ...
    @property
    def type(self) -> str | None: ...
    @property
    def timestamp(self) -> datetime | None: ...


class BrokerIncomingMessage(BrokerEnvelopeMessage, Protocol):
    def ack(self) -> Awaitable[object]: ...
    def nack(self, *, requeue: bool = True) -> Awaitable[object]: ...
    def reject(self, *, requeue: bool = False) -> Awaitable[object]: ...


class BrokerQueue(Protocol):
    def get(
        self,
        *,
        no_ack: bool = False,
        fail: Literal[False],
        timeout: float | None = 5,
    ) -> Awaitable[BrokerIncomingMessage | None]: ...


class BrokerChannel(BrokerClosable, Protocol):
    def get_queue(
        self, name: str, *, ensure: bool = True
    ) -> Awaitable[BrokerQueue]: ...


class BrokerConnection(BrokerClosable, Protocol):
    def channel(
        self, *, publisher_confirms: bool = True
    ) -> Awaitable[BrokerChannel]: ...


type ConnectFn = Callable[..., Awaitable[BrokerConnection]]
