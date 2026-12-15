"""Configure the polling bot, dispatcher isolation and update middleware."""

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.base import BaseStorage
from aiogram.fsm.storage.memory import SimpleEventIsolation

from telegram_gateway.bot.middleware import log_update, pace_replies
from telegram_gateway.bot.settings import GatewayRuntimeSettings


def create_bot(settings: GatewayRuntimeSettings) -> Bot:
    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bot.session.middleware.register(pace_replies)
    return bot


def create_dispatcher(storage: BaseStorage) -> Dispatcher:
    dispatcher = Dispatcher(storage=storage, events_isolation=SimpleEventIsolation())
    # Wrap the initial state read as well as the handlers.
    dispatcher.update.outer_middleware.unregister(dispatcher.fsm)
    dispatcher.update.outer_middleware(log_update)
    dispatcher.update.outer_middleware(dispatcher.fsm)
    return dispatcher
