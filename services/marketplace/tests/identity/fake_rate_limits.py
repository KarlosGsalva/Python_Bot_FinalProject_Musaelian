"""Deterministic fixed windows for application tests."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from math import ceil

from marketplace.identity.application.rate_limits import (
    RateLimitBackendError,
    RateLimitStore,
)
from marketplace.identity.domain.rate_limits import RateLimitDecision
from marketplace.identity.domain.values import IdentityValidationError


class InMemoryRateLimitStore(RateLimitStore):
    def __init__(self, clock: Callable[[], datetime]) -> None:
        self._clock = clock
        self._windows: dict[str, tuple[datetime, int]] = {}
        self.calls: list[tuple[str, int, int]] = []
        self.unavailable = False

    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision:
        # No suspension between reading and updating a window on the event loop.
        self.calls.append((key, max_requests, window_seconds))
        if self.unavailable:
            raise RateLimitBackendError("secret backend details")
        now = self._clock()
        if now.utcoffset() is None:
            raise IdentityValidationError("Rate limit clock must be timezone-aware")
        now = now.astimezone(UTC)
        expires_at, count = self._windows.get(key, (now, 0))
        if now >= expires_at:
            expires_at = now + timedelta(seconds=window_seconds)
            count = 0
        count += 1
        self._windows[key] = expires_at, count
        if count > max_requests:
            retry = ceil((expires_at - now).total_seconds())
            return RateLimitDecision(False, max_requests, 0, retry)
        return RateLimitDecision(True, max_requests, max_requests - count, 0)
