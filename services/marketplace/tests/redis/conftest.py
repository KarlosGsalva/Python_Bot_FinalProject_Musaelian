import pytest

from marketplace.redis.settings import RedisSettings


@pytest.fixture(scope="module")
def settings(redis_settings: RedisSettings) -> RedisSettings:
    return redis_settings
