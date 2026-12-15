"""Reply pacing and sanitized operational logging for polling."""

import asyncio
import time

from aiogram import Bot
from aiogram.client.session.middlewares.base import NextRequestMiddlewareType
from aiogram.dispatcher.event.bases import UNHANDLED, NextMiddlewareType
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.methods import (
    AnswerCallbackQuery,
    Response,
    SendMessage,
    SendPhoto,
    TelegramMethod,
)
from aiogram.types import Chat, TelegramObject, Update
from aiogram.types.update import UpdateTypeLookupError

from telegram_gateway import logging as gateway_logging
from telegram_gateway.bot.listing_moderation_rendering import (
    CALLBACK_PREFIX,
    ENTRY_TOKEN,
)

_MAX_RETRY_AFTER_SECONDS = 10
_UNAVAILABLE = "Сервис временно недоступен. Попробуйте позже."


async def pace_replies[T](
    make_request: NextRequestMiddlewareType[T], bot: Bot, method: TelegramMethod[T]
) -> Response[T]:
    if not isinstance(method, (SendMessage, SendPhoto, AnswerCallbackQuery)):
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
            if isinstance(method, (SendMessage, SendPhoto)):
                await asyncio.sleep(1)
            return response


def _moderation_delivery_failed(event: TelegramObject, error: Exception) -> bool:
    if not isinstance(error, TelegramAPIError) or not isinstance(event, Update):
        return False
    token = event.callback_query.data if event.callback_query else None
    return bool(token and (token == ENTRY_TOKEN or token.startswith(CALLBACK_PREFIX)))


async def _fallback(event: TelegramObject, chat: object, error: Exception) -> None:
    if _moderation_delivery_failed(event, error):
        return
    bot = event.bot
    if bot is None or not isinstance(chat, Chat) or chat.type != ChatType.PRIVATE:
        return
    try:
        await bot.send_message(chat.id, _UNAVAILABLE)
    except Exception:
        # A failed fallback must not expose Telegram diagnostics to polling.
        pass


async def log_update(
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
        await _fallback(event, data.get("event_chat"), exc)
    else:
        gateway_logging.log_update_outcome(
            update_type=update_type,
            status="ignored" if result is UNHANDLED else "handled",
            duration_ms=(time.monotonic() - start) * 1000,
        )
        return result
    finally:
        gateway_logging.reset_correlation_id(token)
