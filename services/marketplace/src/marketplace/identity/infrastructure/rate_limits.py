"""Atomic fixed-window counters for Marketplace identity actions."""

from math import ceil

from redis.asyncio import Redis
from redis.exceptions import RedisError

from marketplace.identity.application.rate_limits import (
    RateLimitBackendError,
    RateLimitStore,
)
from marketplace.identity.domain.rate_limits import RateLimitDecision
from marketplace.identity.domain.values import IdentityValidationError

_CONSUME = """
local count = redis.call('INCR', KEYS[1])
local ttl_ms = redis.call('PTTL', KEYS[1])
if count == 1 or ttl_ms < 0 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
    ttl_ms = tonumber(ARGV[1])
end
return {count, ttl_ms}
"""


def _validate(key: str, max_requests: int, window_seconds: int) -> None:
    if (
        not isinstance(key, str)
        or not key.startswith("marketplace:rl:")
        or not key.isprintable()
        or any(char.isspace() for char in key)
    ):
        raise IdentityValidationError("Invalid rate limit key")
    if type(max_requests) is not int or max_requests <= 0:
        raise IdentityValidationError("Maximum requests must be a positive integer")
    if type(window_seconds) is not int or window_seconds <= 0:
        raise IdentityValidationError("Window seconds must be a positive integer")


class RedisRateLimitStore(RateLimitStore):
    def __init__(self, client: Redis) -> None:
        self._script = client.register_script(_CONSUME)

    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        _validate(key, max_requests, window_seconds)
        try:
            count, ttl_ms = await self._script(keys=[key], args=[window_seconds * 1000])
        except RedisError, TimeoutError, OSError:
            raise RateLimitBackendError("Rate limit backend unavailable") from None
        if count <= max_requests:
            return RateLimitDecision(True, max_requests, max_requests - count, 0)
        retry_after = max(1, ceil(ttl_ms / 1000))
        return RateLimitDecision(False, max_requests, 0, retry_after)
