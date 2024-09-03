import logging
import sys
import asyncio
from bot_settings.config_reader import config

from bot_settings.dispatcher import bot, dp
# from bot.webhook import run_webhook


logger = logging.getLogger(__name__)


async def run_polling() -> None:
    await bot.delete_webhook()
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    # if config.run_mode == "LONG_POLLING":
    asyncio.run(run_polling())
    # elif config.run_mode == "WEBHOOK":
    #     run_webhook()
    # else:
    #     logger.error("Unknown running mode")
    #     sys.exit(1)
