import asyncio
import os
import sys

from telegram_gateway.bot.app import create_gateway_runtime
from telegram_gateway.bot.settings import GatewayRuntimeSettings
from telegram_gateway.logging import configure_gateway_logging


def main() -> int:
    try:
        settings = GatewayRuntimeSettings.from_env(os.environ)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    configure_gateway_logging(level=settings.log_level)
    runtime = create_gateway_runtime(settings)
    asyncio.run(runtime.run_polling())
    return 0


if __name__ == "__main__":
    sys.exit(main())
