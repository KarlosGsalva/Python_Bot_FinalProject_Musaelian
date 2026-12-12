"""Enforce preventive quotas before starting protected identity operations."""

import logging
from collections.abc import Mapping
from types import MappingProxyType
from typing import Protocol

from marketplace.identity.application.authorization import assert_claimed_actor
from marketplace.identity.domain.rate_limits import (
    IDENTITY_RATE_LIMIT_RULES,
    RateLimitAction,
    RateLimitDecision,
    RateLimitFailureMode,
    RateLimitRule,
    rate_limit_key,
    rule_for_action,
)
from marketplace.identity.domain.values import (
    IdentityValidationError,
    TrustedTelegramIdentity,
)


class RateLimitExceededError(RuntimeError):
    def __init__(
        self, action: RateLimitAction, *, retry_after_seconds: int, limit: int
    ) -> None:
        super().__init__("Preventive rate limit exceeded")
        self.action = action
        self.retry_after_seconds = retry_after_seconds
        self.limit = limit


class RateLimiterUnavailableError(RuntimeError):
    def __init__(self, action: RateLimitAction) -> None:
        super().__init__("Preventive rate limiter unavailable")
        self.action = action


class RateLimitBackendError(RuntimeError):
    """The store could not consume quota due to a backend outage or timeout."""


class RateLimitStore(Protocol):
    """Atomically count attempts in a fixed window starting at the first hit.

    Raise RateLimitBackendError if the backend is unavailable.
    """

    async def consume(
        self, *, key: str, max_requests: int, window_seconds: int
    ) -> RateLimitDecision: ...


def _on_backend_failure(rule: RateLimitRule) -> RateLimitDecision:
    if rule.failure_mode is RateLimitFailureMode.FAIL_CLOSED:
        raise RateLimiterUnavailableError(rule.action) from None
    logging.getLogger(__name__).warning(
        "Rate limiter unavailable for %s, allowing request", rule.action.value
    )
    return RateLimitDecision(
        allowed=True,
        limit=rule.max_requests,
        remaining=rule.max_requests,
        retry_after_seconds=0,
        bypassed_due_to_backend_failure=True,
    )


class PreventiveRateLimitService:
    def __init__(
        self,
        store: RateLimitStore,
        *,
        rules: Mapping[RateLimitAction, RateLimitRule] = IDENTITY_RATE_LIMIT_RULES,
    ) -> None:
        if not isinstance(rules, Mapping) or not rules:
            raise IdentityValidationError("A non-empty rate limit mapping is required")
        self._rules = MappingProxyType(dict(rules))
        for action in self._rules:
            rule_for_action(action, self._rules)
        self._store = store

    async def enforce(
        self,
        *,
        actor: TrustedTelegramIdentity,
        action: RateLimitAction,
        claimed_telegram_user_id: int | None = None,
    ) -> RateLimitDecision:
        if not isinstance(actor, TrustedTelegramIdentity):
            raise IdentityValidationError("A trusted Telegram identity is required")
        assert_claimed_actor(actor, claimed_telegram_user_id)
        rule = rule_for_action(action, self._rules)
        key = rate_limit_key(action, actor)
        try:
            decision = await self._store.consume(
                key=key,
                max_requests=rule.max_requests,
                window_seconds=rule.window_seconds,
            )
        except RateLimitBackendError:
            return _on_backend_failure(rule)
        if not isinstance(decision, RateLimitDecision):
            raise IdentityValidationError("Invalid rate limit store decision")
        if not decision.allowed:
            raise RateLimitExceededError(
                action,
                retry_after_seconds=decision.retry_after_seconds,
                limit=decision.limit,
            )
        return decision
