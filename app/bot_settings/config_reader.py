import logging
import sys

from loguru import logger
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from redis.asyncio.client import Redis


# ------ Пременные ---------
class Settings(BaseSettings):
    bot_token: SecretStr
    db_user: str
    db_pass: str
    db_name: str
    db_host: str
    db_url: str

    model_config = SettingsConfigDict(env_file='../.env', env_file_encoding='utf-8')

config = Settings()

# ------ Подключение к базе данных ------

DB_ASYNC_ENGINE = create_async_engine(url=config.db_url, echo=True)

DB_ENGINE = create_engine(config.db_url)
SESSION_MAKER = async_sessionmaker(DB_ASYNC_ENGINE, expire_on_commit=False)

# ------ Параметры WEBHOOK --------

# WEBHOOK_PATH = f"/bot/{config.bot_token.get_secret_value()}"
# WEBHOOK_URI = config.webhook_host + WEBHOOK_PATH


# ------ Настройки логирования ---------


# Установка уровня логирования
log_level = "DEBUG"

# if config.run_mode == "WEBHOOK":
#     log_level = "INFO"
#     DB_ASYNC_ENGINE.echo = False

# Настройка логирования
logger.remove()  # Удаляем все существующие обработчики

logger.add(
    sys.stderr,  # Вывод в стандартный поток ошибок
    level=log_level,
    format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
           "<level>{level: <8}</level> | "
           "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
           "<level>{message}</level>",
    colorize=True,
)

# ------ Инициализируем Redis ---------

REDIS = Redis.from_url("redis://redis:6379/3")
