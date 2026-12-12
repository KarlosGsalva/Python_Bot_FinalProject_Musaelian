import os
from urllib.parse import urlsplit

import pytest

from marketplace.redis.settings import RedisSettings


@pytest.fixture(scope="module")
def settings() -> RedisSettings:
    url = os.environ.get("MARKETPLACE_TEST_REDIS_URL")
    if url is None:
        pytest.skip("MARKETPLACE_TEST_REDIS_URL is unset")
    try:
        config = RedisSettings(url)
    except ValueError:
        pytest.fail("Invalid MARKETPLACE_TEST_REDIS_URL", pytrace=False)
    parsed = urlsplit(url)
    if (
        parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username != "marketplace_rl"
    ):
        pytest.fail("Expected a loopback Marketplace Redis test URL", pytrace=False)
    return config
