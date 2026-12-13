"""Composition and lifecycle of the polling Gateway."""

import asyncio
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.middlewares.base import NextRequestMiddlewareType
from aiogram.dispatcher.event.bases import UNHANDLED, NextMiddlewareType
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.methods import AnswerCallbackQuery, Response, SendMessage, TelegramMethod
from aiogram.types import Chat, TelegramObject, Update
from aiogram.types.update import UpdateTypeLookupError
from redis.asyncio import Redis

from telegram_gateway import logging as gateway_logging
from telegram_gateway.bot.entry_handlers import create_entry_router
from telegram_gateway.bot.fsm import create_fsm_storage
from telegram_gateway.bot.profile_handlers import create_profile_router
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.identity.application.entry import EntryInteractionService
from telegram_gateway.identity.application.profile import ProfileInteractionService
from telegram_gateway.identity.infrastructure.http_client import (
    HttpIdentityGatewayClient,
)
from telegram_gateway.identity.infrastructure.profile_client import (
    HttpProfileGatewayClient,
)
from telegram_gateway.redis.client import (
    check_gateway_redis_connection,
    create_gateway_redis_client,
)

_MAX_RETRY_AFTER_SECONDS = 10
_UNAVAILABLE = "Сервис временно недоступен. Попробуйте позже."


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
    profile_client: HttpProfileGatewayClient
    profile_service: ProfileInteractionService

    async def check_dependencies(self) -> None:
        await check_gateway_redis_connection(self.redis)

    async def aclose(self) -> None:
        async with AsyncExitStack() as stack:
            stack.push_async_callback(self.bot.session.close)
            stack.push_async_callback(self.identity_client.aclose)
            stack.push_async_callback(self.profile_client.aclose)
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


async def _fallback(bot: Bot | None, chat: object) -> None:
    if bot is None or not isinstance(chat, Chat) or chat.type != ChatType.PRIVATE:
        return
    try:
        await bot.send_message(chat.id, _UNAVAILABLE)
    except Exception:
        # A failed fallback must not expose Telegram diagnostics to polling.
        pass


async def _log_update(
    handler: NextMiddlewareType[TelegramObject],
    event: TelegramObject,
    data: dict[str, object],
) -> object:
    try:
        update_type = event.event_type if isinstance(event, Update) else "other"
    except UpdateTypeLookupError:
        update_type = "other"
    start = time.monotonic()
    token = gateway_logging.bind_correlation_id(gateway_logging.new_correlation_id())
    try:
        result = await handler(event, data)
    except Exception as exc:
        gateway_logging.log_update_outcome(
            update_type=update_type,
            status="error",
            duration_ms=(time.monotonic() - start) * 1000,
            failure_type=type(exc).__name__,
        )
        await _fallback(event.bot, data.get("event_chat"))
    else:
        gateway_logging.log_update_outcome(
            update_type=update_type,
            status="ignored" if result is UNHANDLED else "handled",
            duration_ms=(time.monotonic() - start) * 1000,
        )
        return result
    finally:
        gateway_logging.reset_correlation_id(token)


def _create_bot(settings: GatewayRuntimeSettings) -> Bot:
    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bot.session.middleware.register(_pace_replies)
    return bot


def _create_dispatcher(
    storage: RedisStorage,
    entry_service: EntryInteractionService,
    profile_service: ProfileInteractionService,
    settings: GatewayRuntimeSettings,
) -> Dispatcher:
    dispatcher = Dispatcher(storage=storage, events_isolation=SimpleEventIsolation())
    # Wrap the initial state read as well as the handlers.
    dispatcher.update.outer_middleware.unregister(dispatcher.fsm)
    dispatcher.update.outer_middleware(_log_update)
    dispatcher.update.outer_middleware(dispatcher.fsm)
    dispatcher.include_router(
        create_profile_router(profile_service, entry_service, settings)
    )
    dispatcher.include_router(create_entry_router(entry_service, settings))
    return dispatcher


def create_gateway_runtime(
    settings: GatewayRuntimeSettings,
    *,
    bot: Bot | None = None,
    redis: Redis | None = None,
    identity_client: HttpIdentityGatewayClient | None = None,
    profile_client: HttpProfileGatewayClient | None = None,
) -> GatewayRuntime:
    """Build the Gateway without opening network connections."""
    redis = redis if redis is not None else create_gateway_redis_client(settings.redis)
    storage = create_fsm_storage(redis, settings.redis)
    if identity_client is None:
        identity_client = HttpIdentityGatewayClient(settings.marketplace)
    if profile_client is None:
        profile_client = HttpProfileGatewayClient(settings.marketplace)
    entry = EntryInteractionService(identity_client)
    profile = ProfileInteractionService(
        profile_client, required_disclosure_version=settings.disclosure_consent_version
    )
    return GatewayRuntime(
        settings=settings,
        bot=bot if bot is not None else _create_bot(settings),
        dispatcher=_create_dispatcher(storage, entry, profile, settings),
        storage=storage,
        redis=redis,
        identity_client=identity_client,
        entry_service=entry,
        profile_client=profile_client,
        profile_service=profile,
    )
