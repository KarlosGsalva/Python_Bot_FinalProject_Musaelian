import logging
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from aiogram_dialog import setup_dialogs

from bot_settings.config_reader import config, SESSION_MAKER, REDIS

from middlewares import DbSessionMiddleware
from bot_settings.ui_commands import set_ui_commands
# from handlers.admin
# from handlers.main

from dialogs.handlers import start_menu_dialog, start_cmd

logger = logging.getLogger(__name__)

BOT_TOKEN = config.bot_token.get_secret_value()
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))

storage = RedisStorage(REDIS, key_builder=DefaultKeyBuilder(with_destiny=True))
dp = Dispatcher(storage=storage)

dp.update.middleware(DbSessionMiddleware(session_pool=SESSION_MAKER))


@dp.startup()
async def on_startup() -> None:
    dialogs = [
        start_menu_dialog,
    ]

    handlers = [
        start_cmd,
    ]

    # Register handlers
    for handler in handlers:
        dp.include_router(handler.router)

    # Register dialogs
    for dialogs in dialogs:
        dp.include_router(dialogs)

    setup_dialogs(dp)

    # Set bot commands in UI
    await set_ui_commands(bot)
