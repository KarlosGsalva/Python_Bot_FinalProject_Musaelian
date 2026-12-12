"""Native aiogram storage under the disposable gateway_fsm ACL."""

import json
import os
from asyncio import run
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import SendMessage
from aiogram.types import Update

from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.bot.fsm import create_fsm_storage
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.identity.infrastructure.settings import MarketplaceClientSettings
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


@pytest.mark.parametrize("evict", [True, False])
def test_registration_with_native_redis(
    settings: GatewayRedisSettings, evict: bool
) -> None:
    user_id = uuid4().int >> 80
    user = {"id": user_id, "first_name": "Анна", "is_bot": False}
    config = GatewayRuntimeSettings(
        bot_token="42:" + "a" * 24,
        marketplace=MarketplaceClientSettings("http://gateway.test", "disposable"),
        redis=settings,
        terms_version="terms-v1",
        privacy_notice_version="privacy-v1",
    )
    operations: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Actor-Telegram-User-Id"] == str(user_id)
        operations.append(request.url.path.rsplit("/", 1)[1])
        if operations[-1] == "enter":
            return httpx.Response(200, json={"state": "UNREGISTERED", "user": None})
        assert json.loads(request.content) == {
            "display_name": "Анна",
            "accepted_terms_version": "terms-v1",
            "acknowledged_privacy_notice_version": "privacy-v1",
        }
        return httpx.Response(
            201,
            json={
                "user_id": str(uuid4()),
                "display_name": "Анна",
                "telegram_username": None,
                "is_super_moderator": False,
                "permissions": [],
            },
        )

    async def exercise() -> None:
        session = AsyncMock()
        bot = Bot(config.bot_token, session=session)
        client = HttpIdentityGatewayClient(
            config.marketplace, transport=httpx.MockTransport(respond)
        )
        runtime = create_gateway_runtime(config, bot=bot, identity_client=client)
        redis = runtime.redis
        state = f"gateway:fsm:{user_id}:{user_id}:state"
        data = f"gateway:fsm:{user_id}:{user_id}:data"

        async def send(token: str) -> str:
            session.reset_mock()
            message = {
                "message_id": 1,
                "date": 123,
                "chat": {"id": user_id, "type": "private"},
                "from": user,
            }
            event = (
                {"message": message | {"text": token}}
                if token.startswith("/")
                else {
                    "callback_query": {
                        "id": "query",
                        "chat_instance": "private",
                        "from": user,
                        "message": message,
                        "data": token,
                    }
                }
            )
            await runtime.dispatcher.feed_update(
                bot, Update.model_validate({"update_id": 1, **event})
            )
            [result] = [
                call.args[1]
                for call in session.await_args_list
                if isinstance(call.args[1], SendMessage)
            ]
            return result.text

        try:
            await send("/start listing")
            assert json.loads(await redis.execute_command("GET", data)) == {
                "pending_deep_link": "listing"
            }
            for token, step in (
                ("nav:start_registration", "waiting_display_name"),
                ("reg:use_suggested", "waiting_terms_acceptance"),
                ("reg:accept_terms", "waiting_privacy_acknowledgment"),
            ):
                await send(token)
                assert (
                    await redis.execute_command("GET", state)
                    == f"RegistrationStates:{step}"
                )
                assert (
                    0
                    < await redis.execute_command("TTL", data)
                    <= settings.fsm_ttl_seconds
                )
            assert json.loads(await redis.execute_command("GET", data)) == {
                "pending_deep_link": "listing",
                "display_name": "Анна",
                "accepted_terms_version": "terms-v1",
            }
            if evict:
                assert await redis.execute_command("DEL", state, data) == 2
            reply = await send("reg:ack_privacy")
            assert ("/start" if evict else "Регистрация завершена") in reply
            assert operations == ["enter", "enter"] + ([] if evict else ["register"])
            assert await redis.execute_command("EXISTS", state, data) == 0
        finally:
            try:
                await redis.execute_command("DEL", state, data)
            finally:
                await runtime.aclose()

    run(exercise())
