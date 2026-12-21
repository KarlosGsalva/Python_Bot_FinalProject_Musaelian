"""Unit tests for RabbitMQOutboxPublisher outcomes, cancellation and lifecycle."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID

import pytest
from aio_pika import DeliveryMode, Message
from aio_pika.exceptions import (
    AMQPError,
    ChannelInvalidStateError,
    DeliveryError,
    PublishError,
)
from aiormq.abc import DeliveredMessage
from aiormq.exceptions import ChannelAccessRefused
from pamqp.commands import Basic
from pamqp.header import ContentHeader

from marketplace.outbox.application import PublishOutcomeStatus, PublishResult
from marketplace.outbox.domain import (
    OutboxEvent,
    OutboxEventId,
    OutboxStatus,
    OutboxValidationError,
    create_pending_outbox_event,
)
from marketplace.outbox.infrastructure.rabbitmq_publisher import (
    MARKETPLACE_EVENTS_EXCHANGE,
    RabbitMQOutboxPublisher,
    RabbitMQPublisherError,
)
from marketplace.rabbitmq.settings import MarketplaceRabbitMQSettings

SETTINGS = MarketplaceRabbitMQSettings(
    "amqp://marketplace_test_publisher:super_secret_pw@127.0.0.1:5672/marketplace_test",
    timeout_seconds=0.15,
)
OCCURRED_AT = datetime(2026, 12, 21, 12, 34, 56, 123456, tzinfo=UTC)

type PublishHandler = Callable[[Message, str, bool, float | None], Awaitable[object]]


def make_event(
    *,
    event_id: int = 1,
    routing_key: str = "listing.moderation.approved.v1",
    correlation_id: str | None = "corr-ntf-10",
    status: OutboxStatus = OutboxStatus.PENDING,
) -> OutboxEvent:
    event = create_pending_outbox_event(
        event_id=OutboxEventId(UUID(int=event_id)),
        event_type=routing_key,
        aggregate_type="LISTING",
        aggregate_id=UUID(int=100 + event_id),
        routing_key=routing_key,
        payload={
            "event_id": str(UUID(int=event_id)),
            "event_type": routing_key,
            "occurred_at": "2026-12-21T12:34:56.123456Z",
            "nested": [{"ok": True}],
        },
        occurred_at=OCCURRED_AT,
        correlation_id=correlation_id,
    )
    if status is OutboxStatus.PUBLISHED:
        return OutboxEvent(
            event_id=event.event_id,
            event_type=event.event_type,
            aggregate_type=event.aggregate_type,
            aggregate_id=event.aggregate_id,
            routing_key=event.routing_key,
            payload=event.payload,
            occurred_at=event.occurred_at,
            created_at=event.created_at,
            next_attempt_at=event.next_attempt_at,
            correlation_id=event.correlation_id,
            status=OutboxStatus.PUBLISHED,
            published_at=OCCURRED_AT,
            publish_attempts=1,
        )
    return event


class FakeExchange:
    def __init__(self, handler: PublishHandler) -> None:
        self._handler = handler
        self.calls: list[tuple[Message, str, bool, float | None]] = []

    async def publish(
        self,
        message: Message,
        routing_key: str,
        *,
        mandatory: bool = True,
        timeout: float | None = None,
    ) -> object:
        self.calls.append((message, routing_key, mandatory, timeout))
        return await self._handler(message, routing_key, mandatory, timeout)


class FakeChannel:
    def __init__(
        self,
        exchange: FakeExchange,
        *,
        exchange_error: Exception | None = None,
        close_error: Exception | None = None,
        close_delay: float = 0.0,
    ) -> None:
        self._exchange = exchange
        self._exchange_error = exchange_error
        self._close_error = close_error
        self._close_delay = close_delay
        self.is_closed = False
        self.ensure_calls: list[tuple[str, bool]] = []
        self.close_calls = 0

    async def get_exchange(self, name: str, *, ensure: bool = True) -> FakeExchange:
        self.ensure_calls.append((name, ensure))
        if self._exchange_error is not None:
            raise self._exchange_error
        return self._exchange

    async def close(self) -> None:
        self.close_calls += 1
        if self._close_delay > 0:
            await asyncio.sleep(self._close_delay)
        self.is_closed = True
        if self._close_error is not None:
            raise self._close_error


class FakeConnection:
    def __init__(
        self,
        channel: FakeChannel,
        *,
        channel_error: Exception | None = None,
        close_error: Exception | None = None,
        close_delay: float = 0.0,
    ) -> None:
        self._channel = channel
        self._channel_error = channel_error
        self._close_error = close_error
        self._close_delay = close_delay
        self.is_closed = False
        self.channel_kwargs: list[dict[str, bool]] = []
        self.close_calls = 0

    async def channel(
        self, *, publisher_confirms: bool = True, on_return_raises: bool = False
    ) -> FakeChannel:
        self.channel_kwargs.append(
            {
                "publisher_confirms": publisher_confirms,
                "on_return_raises": on_return_raises,
            }
        )
        if self._channel_error is not None:
            raise self._channel_error
        return self._channel

    async def close(self) -> None:
        self.close_calls += 1
        if self._close_delay > 0:
            await asyncio.sleep(self._close_delay)
        self.is_closed = True
        if self._close_error is not None:
            raise self._close_error


def test_publish_accepts_basic_ack_and_sets_exact_envelope_and_properties() -> None:
    async def exercise() -> None:
        async def ok(
            _msg: Message, _rk: str, _mandatory: bool, _timeout: float | None
        ) -> Basic.Ack:
            return Basic.Ack(delivery_tag=1)

        exch = FakeExchange(ok)
        ch = FakeChannel(exch)
        conn = FakeConnection(ch)

        async def connect(url: str, *, timeout: float | None = None) -> FakeConnection:
            assert url == SETTINGS.rabbitmq_url
            assert timeout == SETTINGS.timeout_seconds
            return conn

        async with RabbitMQOutboxPublisher(SETTINGS, connect_fn=connect) as publisher:
            result = await publisher.publish(make_event())

        assert result == PublishResult.accepted()
        assert conn.channel_kwargs == [
            {"publisher_confirms": True, "on_return_raises": True}
        ]
        assert ch.ensure_calls == [(MARKETPLACE_EVENTS_EXCHANGE, True)]
        assert len(exch.calls) == 1
        message, routing_key, mandatory, timeout = exch.calls[0]
        assert routing_key == "listing.moderation.approved.v1"
        assert mandatory is True
        assert timeout == SETTINGS.timeout_seconds
        assert message.delivery_mode is DeliveryMode.PERSISTENT
        assert message.content_type == "application/json"
        assert message.content_encoding == "utf-8"
        assert message.message_id == str(UUID(int=1))
        assert message.correlation_id == "corr-ntf-10"
        assert message.type == "listing.moderation.approved.v1"
        assert message.timestamp == OCCURRED_AT
        assert message.app_id == "marketplace"
        assert json.loads(message.body.decode("utf-8")) == {
            "event_id": str(UUID(int=1)),
            "event_type": "listing.moderation.approved.v1",
            "occurred_at": "2026-12-21T12:34:56.123456Z",
            "nested": [{"ok": True}],
        }
        assert ch.close_calls == 1
        assert conn.close_calls == 1

    asyncio.run(exercise())


def test_rejects_non_pending_or_invalid_event_before_connecting() -> None:
    async def exercise() -> None:
        called = False

        async def connect(_url: str, *, timeout: float | None = None) -> FakeConnection:
            nonlocal called
            called = True
            raise AssertionError("Should not connect")

        publisher = RabbitMQOutboxPublisher(SETTINGS, connect_fn=connect)
        with pytest.raises(OutboxValidationError):
            await publisher.publish("not-an-event")  # ty: ignore[invalid-argument-type]
        with pytest.raises(OutboxValidationError):
            await publisher.publish(make_event(status=OutboxStatus.PUBLISHED))
        assert called is False

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (None, PublishResult.unknown("BROKER_CONFIRM_MISSING")),
        (object(), PublishResult.unknown("BROKER_CONFIRM_UNEXPECTED")),
        (
            Basic.Nack(delivery_tag=1),
            PublishResult.unknown("BROKER_CONFIRM_UNEXPECTED"),
        ),
        (
            PublishError(
                DeliveredMessage(
                    delivery=Basic.Return(reply_code=312, reply_text="NO_ROUTE"),
                    header=ContentHeader(),
                    body=b"{}",
                    channel=None,  # ty: ignore[invalid-argument-type]
                ),
                Basic.Ack(delivery_tag=1),
            ),
            PublishResult.unroutable(),
        ),
        (DeliveryError(None, Basic.Nack()), PublishResult.unknown("BROKER_NACKED")),
        (
            ChannelAccessRefused("denied"),
            PublishResult.unknown("BROKER_ACCESS_REFUSED"),
        ),
        (TimeoutError("confirm"), PublishResult.unknown("BROKER_CONFIRM_TIMEOUT")),
        (
            ChannelInvalidStateError("closed"),
            PublishResult.unknown("BROKER_UNAVAILABLE"),
        ),
        (AMQPError("boom"), PublishResult.unknown("BROKER_UNAVAILABLE")),
        (OSError("reset"), PublishResult.unknown("BROKER_UNAVAILABLE")),
    ],
)
def test_f1_f2_classification_never_auto_republishes(
    outcome: object, expected: PublishResult
) -> None:
    async def exercise() -> None:
        attempts = 0

        async def handle(
            _msg: Message, _rk: str, _mandatory: bool, _timeout: float | None
        ) -> object:
            nonlocal attempts
            attempts += 1
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        exch = FakeExchange(handle)
        ch = FakeChannel(exch)
        conn = FakeConnection(ch)

        async def connect(_url: str, *, timeout: float | None = None) -> FakeConnection:
            return conn

        async with RabbitMQOutboxPublisher(SETTINGS, connect_fn=connect) as publisher:
            result = await publisher.publish(make_event())

        assert result == expected
        assert attempts == 1

    asyncio.run(exercise())


def test_f2_cancellation_invalidates_state_never_masked_by_cleanup_and_recovers() -> (
    None
):
    async def exercise() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        connects = 0

        async def slow_then_ok(
            _msg: Message, _rk: str, _mandatory: bool, _timeout: float | None
        ) -> Basic.Ack:
            if connects == 1:
                started.set()
                await release.wait()
            return Basic.Ack(delivery_tag=1)

        connections: list[FakeConnection] = []

        async def connect(_url: str, *, timeout: float | None = None) -> FakeConnection:
            nonlocal connects
            connects += 1
            exch = FakeExchange(slow_then_ok)
            ch = FakeChannel(
                exch,
                close_error=RuntimeError("cleanup failure") if connects == 1 else None,
            )
            conn = FakeConnection(
                ch,
                close_error=RuntimeError("conn close failure")
                if connects == 1
                else None,
            )
            connections.append(conn)
            return conn

        publisher = RabbitMQOutboxPublisher(SETTINGS, connect_fn=connect)
        await publisher.open()
        task = asyncio.create_task(publisher.publish(make_event(event_id=1)))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert connections[0].close_calls == 1
        result = await publisher.publish(make_event(event_id=2))
        assert result.status is PublishOutcomeStatus.ACCEPTED
        assert connects == 2
        await publisher.aclose()

    asyncio.run(exercise())


def test_f5_partial_init_failure_closes_connection_with_sanitized_error() -> None:
    async def exercise() -> None:
        async def noop(
            _msg: Message, _rk: str, _mandatory: bool, _timeout: float | None
        ) -> object:
            return None

        exch = FakeExchange(noop)
        ch = FakeChannel(exch, exchange_error=AMQPError(f"bad {SETTINGS.rabbitmq_url}"))
        conn = FakeConnection(ch)

        async def connect(_url: str, *, timeout: float | None = None) -> FakeConnection:
            return conn

        publisher = RabbitMQOutboxPublisher(SETTINGS, connect_fn=connect)
        with pytest.raises(RabbitMQPublisherError) as exc_info:
            await publisher.open()
        assert "super_secret_pw" not in str(exc_info.value)
        assert ch.close_calls == 1
        assert conn.close_calls == 1

    asyncio.run(exercise())


def test_f5_bounded_timeouts_concurrent_close_repeated_close_and_reconnect() -> None:
    async def exercise() -> None:
        in_publish = asyncio.Event()
        finish_publish = asyncio.Event()
        connects = 0

        async def connect(_url: str, *, timeout: float | None = None) -> FakeConnection:
            nonlocal connects
            connects += 1
            if connects == 1:
                await asyncio.sleep(1.0)
            if connects == 2:

                async def fail_once(
                    _msg: Message, _rk: str, _mandatory: bool, _timeout: float | None
                ) -> object:
                    raise AMQPError("drop")

                return FakeConnection(FakeChannel(FakeExchange(fail_once)))

            async def gated_ok(
                _msg: Message, _rk: str, _mandatory: bool, _timeout: float | None
            ) -> Basic.Ack:
                in_publish.set()
                await finish_publish.wait()
                return Basic.Ack(delivery_tag=1)

            return FakeConnection(
                FakeChannel(FakeExchange(gated_ok), close_delay=1.0),
                close_delay=1.0,
            )

        publisher = RabbitMQOutboxPublisher(SETTINGS, connect_fn=connect)
        with pytest.raises(RabbitMQPublisherError):
            await publisher.open()
        assert await publisher.publish(make_event(event_id=1)) == PublishResult.unknown(
            "BROKER_UNAVAILABLE"
        )

        pub_task = asyncio.create_task(publisher.publish(make_event(event_id=2)))
        await in_publish.wait()
        close_task = asyncio.create_task(publisher.aclose())
        finish_publish.set()
        assert await pub_task == PublishResult.accepted()
        await asyncio.wait_for(close_task, timeout=1.0)
        await publisher.aclose()

        with pytest.raises(RabbitMQPublisherError):
            await publisher.publish(make_event(event_id=3))

    asyncio.run(exercise())


def test_f2_cancel_during_aclose_channel_cleanup_still_closes_connection() -> None:
    async def exercise() -> None:
        in_ch_close = asyncio.Event()
        release_ch_close = asyncio.Event()

        class CancellableChannel(FakeChannel):
            async def close(self) -> None:
                self.close_calls += 1
                in_ch_close.set()
                await release_ch_close.wait()
                self.is_closed = True

        async def ok(
            _msg: Message, _rk: str, _mandatory: bool, _timeout: float | None
        ) -> Basic.Ack:
            return Basic.Ack(delivery_tag=1)

        ch = CancellableChannel(FakeExchange(ok))
        conn = FakeConnection(ch)

        async def connect(_url: str, *, timeout: float | None = None) -> FakeConnection:
            return conn

        publisher = RabbitMQOutboxPublisher(SETTINGS, connect_fn=connect)
        await publisher.open()
        close_task = asyncio.create_task(publisher.aclose())
        await in_ch_close.wait()
        close_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close_task
        assert ch.close_calls == 1
        assert conn.close_calls == 1
        assert conn.is_closed is True

    asyncio.run(exercise())


def test_f2_cancel_during_failed_init_cleanup_closes_conn_and_propagates_cancel() -> (
    None
):
    async def exercise() -> None:
        in_ch_close = asyncio.Event()
        release_ch_close = asyncio.Event()

        class CancellableChannel(FakeChannel):
            async def close(self) -> None:
                self.close_calls += 1
                in_ch_close.set()
                await release_ch_close.wait()
                self.is_closed = True

        async def noop(
            _msg: Message, _rk: str, _mandatory: bool, _timeout: float | None
        ) -> object:
            return None

        ch = CancellableChannel(
            FakeExchange(noop), exchange_error=AMQPError("exchange missing")
        )
        conn = FakeConnection(ch)

        async def connect(_url: str, *, timeout: float | None = None) -> FakeConnection:
            return conn

        publisher = RabbitMQOutboxPublisher(SETTINGS, connect_fn=connect)
        open_task = asyncio.create_task(publisher.open())
        await in_ch_close.wait()
        open_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await open_task
        assert ch.close_calls == 1
        assert conn.close_calls == 1
        assert conn.is_closed is True

    asyncio.run(exercise())
