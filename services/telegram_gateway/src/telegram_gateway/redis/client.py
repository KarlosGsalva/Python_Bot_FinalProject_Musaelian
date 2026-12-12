from redis.asyncio import Redis

from telegram_gateway.redis.settings import GatewayRedisSettings


def create_gateway_redis_client(settings: GatewayRedisSettings) -> Redis:
    return Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_connect_timeout=settings.timeout_seconds,
        socket_timeout=settings.timeout_seconds,
    )


async def check_gateway_redis_connection(client: Redis) -> None:
    """Verify connectivity and credentials, propagating Redis failures."""
    await client.ping()
