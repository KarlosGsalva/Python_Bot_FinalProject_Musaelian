"""Native aiogram storage under the disposable gateway_fsm ACL."""

import os
from asyncio import run
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from telegram_gateway.bot.fsm import create_fsm_storage
from telegram_gateway.redis.client import create_gateway_redis_client
from telegram_gateway.redis.settings import GatewayRedisSettings

pytestmark = pytest.mark.redis


@pytest.fixture
def settings() -> GatewayRedisSettings:
    url = os.environ.get("GATEWAY_TEST_REDIS_URL")
    if url is None:
        pytest.skip("GATEWAY_TEST_REDIS_URL is unset")
    try:
        config = GatewayRedisSettings(url, fsm_ttl_seconds=120)
    except ValueError:
        pytest.fail("Invalid GATEWAY_TEST_REDIS_URL", pytrace=False)
    if urlsplit(url).hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("GATEWAY_TEST_REDIS_URL must use loopback", pytrace=False)
    return config


def test_native_fsm_isolation_expiry_and_recovery(
    settings: GatewayRedisSettings,
) -> None:
    async def exercise() -> None:
        redis = create_gateway_redis_client(settings)
        storage = create_fsm_storage(redis, settings)
        base = uuid4().int >> 80
        keys = [
            StorageKey(bot_id=1, chat_id=base, user_id=base),
            StorageKey(bot_id=1, chat_id=base, user_id=base + 1),
            StorageKey(bot_id=1, chat_id=base + 1, user_id=base),
        ]
        names = [
            (
                storage.key_builder.build(key, "state"),
                storage.key_builder.build(key, "data"),
            )
            for key in keys
        ]
        try:
            for index, key in enumerate(keys):
                await storage.set_state(key, f"step_{index}")
                await storage.set_data(key, {"step": index})
            for state, data in names:
                for name in (state, data):
                    assert name.startswith("gateway:fsm:")
                    assert (
                        0
                        < await redis.execute_command("TTL", name)
                        <= settings.fsm_ttl_seconds
                    )

            await FSMContext(storage, keys[0]).clear()
            assert await redis.execute_command("EXISTS", *names[0]) == 0
            for index, key in enumerate(keys[1:], start=1):
                assert await storage.get_state(key) == f"step_{index}"
                assert await storage.get_data(key) == {"step": index}
                assert await redis.execute_command("DEL", *names[index]) == 2
            for key in keys:
                assert await storage.get_state(key) is None
                assert await storage.get_data(key) == {}
        finally:
            try:
                for pair in names:
                    await redis.execute_command("DEL", *pair)
            finally:
                await storage.close()

    run(exercise())
