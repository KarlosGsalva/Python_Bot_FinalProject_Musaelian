from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from redis.asyncio import Redis

from telegram_gateway.redis.settings import GatewayRedisSettings


def create_fsm_storage(redis: Redis, settings: GatewayRedisSettings) -> RedisStorage:
    """Store only expiring interaction state within the Gateway ACL."""
    return RedisStorage(
        redis=redis,
        state_ttl=settings.fsm_ttl_seconds,
        data_ttl=settings.fsm_ttl_seconds,
        key_builder=DefaultKeyBuilder(prefix=settings.key_prefix),
    )
