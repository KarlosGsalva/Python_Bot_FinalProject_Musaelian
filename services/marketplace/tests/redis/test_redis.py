"""Server-enforced permissions on the disposable Marketplace test instance."""

import os
from asyncio import run
from socket import socket
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import AuthenticationError, ConnectionError, NoPermissionError

from marketplace.redis.client import check_redis_connection, create_redis_client
from marketplace.redis.settings import RedisSettings

pytestmark = pytest.mark.redis


@pytest.fixture(scope="module", autouse=True)
def settings() -> RedisSettings:
    url = os.environ.get("MARKETPLACE_TEST_REDIS_URL")
    if url is None:
        pytest.skip("MARKETPLACE_TEST_REDIS_URL is unset")
    try:
        config = RedisSettings(url)
    except ValueError:
        pytest.fail("Invalid MARKETPLACE_TEST_REDIS_URL", pytrace=False)
    parsed = urlsplit(url)
    if (
        parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username != "marketplace_rl"
    ):
        pytest.fail("Expected a loopback Marketplace Redis test URL", pytrace=False)
    return config


def test_preventive_commands(settings: RedisSettings) -> None:
    async def exercise() -> None:
        key = f"marketplace:rl:test:{uuid4().hex}"
        async with create_redis_client(settings) as client:
            await check_redis_connection(client)
            try:
                assert await client.execute_command("SET", key, "1")
                assert await client.execute_command("GET", key) == "1"
                assert await client.execute_command("INCR", key) == 2
                assert await client.execute_command("PEXPIRE", key, 60000)
                assert 0 < await client.execute_command("PTTL", key) <= 60000
                script = "return redis.call('GET', KEYS[1])"
                assert await client.execute_command("EVAL", script, 1, key) == "2"
                assert await client.execute_command("DEL", key) == 1
            finally:
                await client.execute_command("DEL", key)

    run(exercise())


@pytest.mark.parametrize(
    "command",
    [
        ("GET", "gateway:fsm:test"),
        ("SET", "gateway:fsm:test", "blocked", "NX", "XX"),
        ("GET", "unprefixed:key"),
        ("SET", "unprefixed:key", "blocked", "NX", "XX"),
        ("FLUSHDB", "INVALID"),
        ("FLUSHALL", "INVALID"),
        ("CONFIG", "GET", "*"),
        ("ACL", "LIST"),
        ("KEYS", "*"),
    ],
)
def test_forbidden_commands(settings: RedisSettings, command: tuple[str, ...]) -> None:
    async def exercise() -> None:
        async with create_redis_client(settings) as client:
            # ACL checks precede option parsing. Invalid write options prevent
            # mutation even if a test account is accidentally overprivileged.
            with pytest.raises(NoPermissionError):
                await client.execute_command(*command)

    run(exercise())


def test_unauthenticated_connection_is_rejected(settings: RedisSettings) -> None:
    async def exercise() -> None:
        url = urlsplit(settings.redis_url)
        async with Redis(
            host=url.hostname or "localhost",
            port=url.port or 6379,
            ssl=url.scheme == "rediss",
            retry=Retry(NoBackoff(), 0),
        ) as client:
            with pytest.raises(AuthenticationError):
                await check_redis_connection(client)

    run(exercise())


def test_unreachable_server_raises_connection_error() -> None:
    async def exercise() -> None:
        # Reserve a loopback port without opening a listening socket.
        with socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            async with Redis(
                host="127.0.0.1",
                port=reserved.getsockname()[1],
                retry=Retry(NoBackoff(), 0),
            ) as client:
                with pytest.raises(ConnectionError):
                    await check_redis_connection(client)

    run(exercise())
