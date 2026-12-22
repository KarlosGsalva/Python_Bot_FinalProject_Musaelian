"""Isolated disposable RabbitMQ test fixtures restricted to marketplace_test."""

import asyncio
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field

import aio_pika
import pytest
from yarl import URL

from notification.rabbitmq.settings import (
    NOTIFICATION_LISTING_MODERATION_QUEUE,
    NotificationRabbitMQSettings,
    validate_amqp_url,
)

PUBLISHER_URL_VAR = "MARKETPLACE_TEST_RABBITMQ_URL"
CONSUMER_URL_VAR = "NOTIFICATION_TEST_RABBITMQ_URL"
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_PUBLISHER_ALLOWED = frozenset({("marketplace_test_publisher", "marketplace_test")})


@dataclass(frozen=True, slots=True)
class NotificationRabbitMQTestConfig:
    publisher_url: str = field(repr=False)
    consumer: NotificationRabbitMQSettings


def validate_test_rabbitmq_pair(
    environ: Mapping[str, str],
) -> NotificationRabbitMQTestConfig | None:
    pub_raw = environ.get(PUBLISHER_URL_VAR)
    con_raw = environ.get(CONSUMER_URL_VAR)
    if pub_raw is None and con_raw is None:
        return None
    if pub_raw is None or con_raw is None:
        raise ValueError(
            "Both MARKETPLACE_TEST_RABBITMQ_URL and NOTIFICATION_TEST_RABBITMQ_URL are required"
        )
    consumer = NotificationRabbitMQSettings(con_raw)
    con = URL(consumer.rabbitmq_url)
    if (
        con.host not in _LOOPBACK
        or con.port is None
        or con.user != "notification_test_consumer"
        or con.path != "/marketplace_test"
    ):
        raise ValueError("Consumer test URL must target loopback marketplace_test")
    validate_amqp_url(
        pub_raw, allowed_user_vhosts=_PUBLISHER_ALLOWED, key=PUBLISHER_URL_VAR
    )
    pub = URL(pub_raw)
    if pub.host != con.host or pub.port != con.port:
        raise ValueError(
            "Publisher test URL must match loopback marketplace_test broker"
        )
    return NotificationRabbitMQTestConfig(publisher_url=pub_raw, consumer=consumer)


async def drain_test_queue(consumer_url: str) -> None:
    conn = await asyncio.wait_for(aio_pika.connect(consumer_url, timeout=5.0), 5.0)
    try:
        ch = await asyncio.wait_for(conn.channel(publisher_confirms=False), 5.0)
        queue = await asyncio.wait_for(
            ch.get_queue(NOTIFICATION_LISTING_MODERATION_QUEUE, ensure=True), 5.0
        )
        await asyncio.wait_for(queue.purge(), 5.0)
    finally:
        await asyncio.wait_for(conn.close(), 5.0)


@pytest.fixture
def notification_rabbitmq_test_config() -> Iterator[NotificationRabbitMQTestConfig]:
    try:
        config = validate_test_rabbitmq_pair(os.environ)
    except ValueError as exc:
        pytest.fail(str(exc), pytrace=False)
    if config is None:
        pytest.skip("Notification RabbitMQ test URLs are unset")
    asyncio.run(drain_test_queue(config.consumer.rabbitmq_url))
    try:
        yield config
    finally:
        asyncio.run(drain_test_queue(config.consumer.rabbitmq_url))
