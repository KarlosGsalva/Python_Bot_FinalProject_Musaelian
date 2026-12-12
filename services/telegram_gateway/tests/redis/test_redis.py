"""Server-enforced permissions on the disposable Gateway Redis test instance."""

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

from telegram_gateway.redis.client import (
    check_gateway_redis_connection,
    create_gateway_redis_client,
)
from telegram_gateway.redis.settings import GatewayRedisSettings

pytestmark = pytest.mark.redis


@pytest.fixture(scope="module")
def settings() -> GatewayRedisSettings:
    url = os.environ.get("GATEWAY_TEST_REDIS_URL")
    if url is None:
        pytest.skip("GATEWAY_TEST_REDIS_URL is unset")
    try:
        config = GatewayRedisSettings(url)
    except ValueError:
        pytest.fail("Invalid GATEWAY_TEST_REDIS_URL", pytrace=False)
    if urlsplit(url).hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("GATEWAY_TEST_REDIS_URL must use loopback", pytrace=False)
    return config


def test_fsm_commands(settings: GatewayRedisSettings) -> None:
    async def exercise() -> None:
        prefix = f"{settings.key_prefix}:test:{uuid4().hex}"
        state, data = f"{prefix}:state", f"{prefix}:data"
        async with create_gateway_redis_client(settings) as client:
            await check_gateway_redis_connection(client)
            try:
                assert await client.execute_command("SET", state, "ready", "EX", 60)
                assert await client.execute_command("GET", state) == "ready"
                assert 0 < await client.execute_command("TTL", state) <= 60
                assert await client.execute_command("EXPIRE", state, 120)
                assert 60 < await client.execute_command("TTL", state) <= 120
                assert await client.execute_command("PEXPIRE", state, 60000)
                assert 0 < await client.execute_command("PTTL", state) <= 60000
                assert await client.execute_command("TYPE", state) == "string"
                assert await client.execute_command("SET", data, "{}", "EX", 60)
                assert await client.execute_command("EXISTS", state, data) == 2
                assert await client.execute_command("MGET", state, data) == [
                    "ready",
                    "{}",
                ]
                assert await client.execute_command("DEL", state) == 1
                assert await client.execute_command("UNLINK", data) == 1
                assert await client.execute_command("EXISTS", state, data) == 0
            finally:
                await client.execute_command("DEL", state, data)

    run(exercise())


@pytest.mark.parametrize(
    "command",
    [
        ("GET", "marketplace:rl:test"),
        ("SET", "marketplace:rl:test", "blocked", "NX", "XX"),
        ("GET", "unprefixed:key"),
        ("SET", "unprefixed:key", "blocked", "NX", "XX"),
        ("EVAL", "return 1", "0"),
        ("FLUSHDB", "INVALID"),
        ("FLUSHALL", "INVALID"),
        ("CONFIG", "GET", "*"),
        ("ACL", "LIST"),
        ("KEYS", "*"),
    ],
)
def test_forbidden_commands(
    settings: GatewayRedisSettings, command: tuple[str, ...]
) -> None:
    async def exercise() -> None:
        async with create_gateway_redis_client(settings) as client:
            # Redis checks ACLs before options. Invalid options prevent accidental
            # writes or flushes even if the account has excessive privileges.
            with pytest.raises(NoPermissionError):
                await client.execute_command(*command)

    run(exercise())


def test_unauthenticated_connection(settings: GatewayRedisSettings) -> None:
    async def exercise() -> None:
        url = urlsplit(settings.redis_url)
        async with Redis(
            host=url.hostname or "localhost",
            port=url.port or 6379,
            ssl=url.scheme == "rediss",
            retry=Retry(NoBackoff(), 0),
        ) as client:
            with pytest.raises(AuthenticationError):
                await check_gateway_redis_connection(client)

    run(exercise())


@pytest.mark.usefixtures("settings")
def test_unreachable_server() -> None:
    async def exercise() -> None:
        # Keep the loopback port reserved without listening on it.
        with socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            async with Redis(
                host="127.0.0.1",
                port=reserved.getsockname()[1],
                retry=Retry(NoBackoff(), 0),
            ) as client:
                with pytest.raises(ConnectionError):
                    await check_gateway_redis_connection(client)

    run(exercise())
