"""Isolated disposable RabbitMQ test fixtures restricted to marketplace_test."""

import asyncio
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

import aio_pika
import pytest
from yarl import URL

from marketplace.rabbitmq.settings import (
    MarketplaceRabbitMQSettings,
    validate_amqp_url,
)

PUBLISHER_URL_VAR = "MARKETPLACE_TEST_RABBITMQ_URL"
CONSUMER_URL_VAR = "NOTIFICATION_TEST_RABBITMQ_URL"
TEST_QUEUE = "notification.listing_moderation.v1"
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_CONSUMER_ALLOWED = frozenset({("notification_test_consumer", "marketplace_test")})


@dataclass(frozen=True, slots=True)
class RabbitMQTestConfig:
    publisher: MarketplaceRabbitMQSettings
    consumer_url: str


def validate_test_rabbitmq_pair(
    environ: Mapping[str, str],
) -> RabbitMQTestConfig | None:
    pub_raw = environ.get(PUBLISHER_URL_VAR)
    con_raw = environ.get(CONSUMER_URL_VAR)
    if pub_raw is None and con_raw is None:
        return None
    if pub_raw is None or con_raw is None:
        raise ValueError(
            "Both MARKETPLACE_TEST_RABBITMQ_URL and NOTIFICATION_TEST_RABBITMQ_URL are required"
        )
    publisher = MarketplaceRabbitMQSettings(pub_raw)
    pub = URL(publisher.rabbitmq_url)
    if (
        pub.host not in _LOOPBACK
        or pub.port is None
        or pub.user != "marketplace_test_publisher"
        or pub.path != "/marketplace_test"
    ):
        raise ValueError("Publisher test URL must target loopback marketplace_test")
    validate_amqp_url(
        con_raw, allowed_user_vhosts=_CONSUMER_ALLOWED, key=CONSUMER_URL_VAR
    )
    con = URL(con_raw)
    if con.host != pub.host or con.port != pub.port:
        raise ValueError(
            "Consumer test URL must match loopback marketplace_test broker"
        )
    return RabbitMQTestConfig(publisher=publisher, consumer_url=con_raw)


async def drain_test_queue(consumer_url: str) -> None:
    conn = await asyncio.wait_for(aio_pika.connect(consumer_url, timeout=5.0), 5.0)
    try:
        ch = await asyncio.wait_for(conn.channel(), 5.0)
        queue = await asyncio.wait_for(ch.get_queue(TEST_QUEUE, ensure=True), 5.0)
        await asyncio.wait_for(queue.purge(), 5.0)
    finally:
        await asyncio.wait_for(conn.close(), 5.0)


@pytest.fixture
def rabbitmq_test_config() -> Iterator[tuple[MarketplaceRabbitMQSettings, str]]:
    try:
        config = validate_test_rabbitmq_pair(os.environ)
    except ValueError as exc:
        pytest.fail(str(exc), pytrace=False)
    if config is None:
        pytest.skip("Marketplace RabbitMQ test URLs are unset")
    asyncio.run(drain_test_queue(config.consumer_url))
    try:
        yield config.publisher, config.consumer_url
    finally:
        asyncio.run(drain_test_queue(config.consumer_url))
