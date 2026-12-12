"""Composition and lifecycle of the polling Gateway."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.middlewares.base import NextRequestMiddlewareType
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.methods import AnswerCallbackQuery, Response, SendMessage, TelegramMethod
from redis.asyncio import Redis

from telegram_gateway.bot.entry_handlers import create_entry_router
from telegram_gateway.bot.fsm import create_fsm_storage
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.redis.client import (
    check_gateway_redis_connection,
    create_gateway_redis_client,
)

_MAX_RETRY_AFTER_SECONDS = 10


@dataclass(slots=True)
class GatewayRuntime:
    """Owns the clients, including any supplied by the caller."""

    settings: GatewayRuntimeSettings
    bot: Bot
    dispatcher: Dispatcher
    storage: RedisStorage
    redis: Redis
    identity_client: HttpIdentityGatewayClient
    entry_service: EntryInteractionService

    async def check_dependencies(self) -> None:
        await check_gateway_redis_connection(self.redis)

    async def aclose(self) -> None:
        async with AsyncExitStack() as stack:
            stack.push_async_callback(self.bot.session.close)
            stack.push_async_callback(self.identity_client.aclose)
            stack.push_async_callback(self.storage.close)

    async def run_polling(self, *, allowed_updates: list[str] | None = None) -> None:
        try:
            await self.check_dependencies()
            await self.dispatcher.start_polling(
                self.bot, allowed_updates=allowed_updates
            )
        finally:
            await self.aclose()


async def _pace_replies[T](
    make_request: NextRequestMiddlewareType[T], bot: Bot, method: TelegramMethod[T]
) -> Response[T]:
    if not isinstance(method, (SendMessage, AnswerCallbackQuery)):
        return await make_request(bot, method)
    retried = False
    while True:
        try:
            response = await make_request(bot, method)
        except TelegramRetryAfter as error:
            if retried or error.retry_after > _MAX_RETRY_AFTER_SECONDS:
                raise
            await asyncio.sleep(max(0, error.retry_after))
            retried = True
        else:
            # The dispatcher holds this private chat's FSM lock until the reply returns.
            if isinstance(method, SendMessage):
                await asyncio.sleep(1)
            return response


def _create_bot(settings: GatewayRuntimeSettings) -> Bot:
    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bot.session.middleware.register(_pace_replies)
    return bot


def create_gateway_runtime(
    settings: GatewayRuntimeSettings,
    *,
    bot: Bot | None = None,
    redis: Redis | None = None,
    identity_client: HttpIdentityGatewayClient | None = None,
) -> GatewayRuntime:
    """Build the Gateway without opening network connections."""
    if redis is None:
        redis = create_gateway_redis_client(settings.redis)
    storage = create_fsm_storage(redis, settings.redis)
    if identity_client is None:
        identity_client = HttpIdentityGatewayClient(settings.marketplace)
    if bot is None:
        bot = _create_bot(settings)
    entry_service = EntryInteractionService(identity_client)
    dispatcher = Dispatcher(storage=storage, events_isolation=SimpleEventIsolation())
    dispatcher.include_router(create_entry_router(entry_service, settings))
    return GatewayRuntime(
        settings=settings,
        bot=bot,
        dispatcher=dispatcher,
        storage=storage,
        redis=redis,
        identity_client=identity_client,
        entry_service=entry_service,
    )
