"""Atomic Marketplace fixed windows on the disposable Redis test instance."""

from asyncio import gather, run, sleep
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from math import ceil
from secrets import randbelow
from socket import socket
from time import monotonic_ns
from typing import cast
from unittest.mock import patch

import pytest
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from marketplace.identity.application.rate_limits import (
    PreventiveRateLimitService,
    RateLimitBackendError,
    RateLimiterUnavailableError,
    RateLimitExceededError,
)
from marketplace.identity.domain.rate_limits import (
    RateLimitAction,
    RateLimitDecision,
    RateLimitFailureMode,
    RateLimitRule,
    rate_limit_key,
    rule_for_action,
)
from marketplace.identity.domain.values import (
    IdentityValidationError,
    TelegramUserId,
    TrustedTelegramIdentity,
)
from marketplace.identity.infrastructure.rate_limits import RedisRateLimitStore
from marketplace.redis.client import create_redis_client
from marketplace.redis.settings import RedisSettings

pytestmark = pytest.mark.redis
REGISTER = RateLimitAction.IDENTITY_REGISTER
ENTER = RateLimitAction.IDENTITY_ENTER
CLOSED = RateLimitFailureMode.FAIL_CLOSED


@pytest.fixture
def actor() -> TrustedTelegramIdentity:
    return TrustedTelegramIdentity(TelegramUserId(1 + randbelow(2**52 - 1)))


@asynccontextmanager
async def window(settings: RedisSettings, key: str) -> AsyncGenerator[Redis]:
    async with create_redis_client(settings) as client:
        assert await client.execute_command("PTTL", key) == -2
        try:
            yield client
        finally:
            await client.execute_command("DEL", key)


@pytest.mark.parametrize(
    "rule", [RateLimitRule(REGISTER, 3, 10, CLOSED), rule_for_action(REGISTER)]
)
def test_exact_threshold(
    settings: RedisSettings, actor: TrustedTelegramIdentity, rule: RateLimitRule
) -> None:
    async def exercise() -> None:
        key = rate_limit_key(REGISTER, actor)
        async with window(settings, key) as client:
            limiter = PreventiveRateLimitService(
                RedisRateLimitStore(client), rules={REGISTER: rule}
            )
            for remaining in reversed(range(rule.max_requests)):
                decision = await limiter.enforce(actor=actor, action=REGISTER)
                assert decision == RateLimitDecision(
                    True, rule.max_requests, remaining, 0
                )
            with pytest.raises(RateLimitExceededError) as error:
                await limiter.enforce(actor=actor, action=REGISTER)
            assert error.value.limit == rule.max_requests
            assert 1 <= error.value.retry_after_seconds <= rule.window_seconds
            ttl = await client.execute_command("PTTL", key)
            assert 0 < ttl <= rule.window_seconds * 1000
            assert await client.execute_command("GET", key) == str(
                rule.max_requests + 1
            )

    run(exercise())


def test_concurrent_registration_burst(
    settings: RedisSettings, actor: TrustedTelegramIdentity
) -> None:
    async def exercise() -> None:
        key = rate_limit_key(REGISTER, actor)
        async with window(settings, key) as client:
            limiter = PreventiveRateLimitService(RedisRateLimitStore(client))
            results = await gather(
                *(limiter.enforce(actor=actor, action=REGISTER) for _ in range(10)),
                return_exceptions=True,
            )
            allowed = [r for r in results if isinstance(r, RateLimitDecision)]
            denied = [r for r in results if isinstance(r, RateLimitExceededError)]
            assert len(allowed) == len(denied) == 5
            assert {r.remaining for r in allowed if r.allowed} == set(range(5))
            assert all(1 <= error.retry_after_seconds <= 60 for error in denied)
            assert await client.execute_command("GET", key) == "10"

    run(exercise())


def test_expired_window_restores_quota(
    settings: RedisSettings, actor: TrustedTelegramIdentity
) -> None:
    async def exercise() -> None:
        key = rate_limit_key(REGISTER, actor)
        async with window(settings, key) as client:
            limiter = PreventiveRateLimitService(
                RedisRateLimitStore(client),
                rules={REGISTER: RateLimitRule(REGISTER, 2, 1, CLOSED)},
            )
            for remaining in (1, 0):
                decision = await limiter.enforce(actor=actor, action=REGISTER)
                assert decision.remaining == remaining
            with pytest.raises(RateLimitExceededError) as error:
                await limiter.enforce(actor=actor, action=REGISTER)
            assert error.value.retry_after_seconds == 1
            await sleep(1.1)
            fresh = await limiter.enforce(actor=actor, action=REGISTER)
            assert fresh == RateLimitDecision(True, 2, 1, 0)

    run(exercise())


def test_repairs_missing_expiry_without_extending_an_existing_window(
    settings: RedisSettings, actor: TrustedTelegramIdentity
) -> None:
    async def exercise() -> None:
        key = rate_limit_key(REGISTER, actor)
        async with window(settings, key) as client:
            store = RedisRateLimitStore(client)
            await client.execute_command("SET", key, 5)
            decision = await store.consume(key=key, max_requests=5, window_seconds=60)
            assert decision == RateLimitDecision(False, 5, 0, 60)
            assert 0 < await client.execute_command("PTTL", key) <= 60000
            await client.execute_command("PEXPIRE", key, 10500)
            blocked = await store.consume(key=key, max_requests=5, window_seconds=60)
            ttl = await client.execute_command("PTTL", key)
            assert 0 < ttl <= 10500
            assert not blocked.allowed
            assert ceil(ttl / 1000) <= blocked.retry_after_seconds <= 11

    run(exercise())


@pytest.mark.usefixtures("settings")
def test_unreachable_backend_is_sanitized(
    actor: TrustedTelegramIdentity, caplog: pytest.LogCaptureFixture
) -> None:
    async def exercise() -> None:
        with socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            async with Redis(
                host="127.0.0.1",
                port=reserved.getsockname()[1],
                username="marketplace_rl",
                retry=Retry(NoBackoff(), 0),
            ) as client:
                store = RedisRateLimitStore(client)
                limiter = PreventiveRateLimitService(store)
                with pytest.raises(RateLimitBackendError) as backend:
                    await store.consume(
                        key=rate_limit_key(REGISTER, actor),
                        max_requests=5,
                        window_seconds=60,
                    )
                assert str(backend.value) == "Rate limit backend unavailable"
                assert backend.value.__suppress_context__
                with pytest.raises(RateLimiterUnavailableError) as error:
                    await limiter.enforce(actor=actor, action=REGISTER)
                assert str(error.value) == "Preventive rate limiter unavailable"
                assert error.value.__suppress_context__
                decision = await limiter.enforce(actor=actor, action=ENTER)
                assert decision.allowed and decision.bypassed_due_to_backend_failure
                assert "127.0.0.1" not in caplog.text
                assert "marketplace_rl" not in caplog.text

    run(exercise())


@pytest.mark.parametrize(
    ("key", "limit", "seconds"),
    [
        ("gateway:fsm:test", 1, 1),
        ("unprefixed", 1, 1),
        (None, 1, 1),
        ("marketplace:rl:bad key", 1, 1),
        ("marketplace:rl:bad\x00", 1, 1),
        ("marketplace:rl:test", 0, 1),
        ("marketplace:rl:test", 1, -1),
        ("marketplace:rl:test", True, 1),
        ("marketplace:rl:test", 1, True),
        ("marketplace:rl:test", 1.5, 1),
        ("marketplace:rl:test", 1, 1.5),
    ],
)
def test_invalid_arguments_never_send_a_command(
    settings: RedisSettings, key: object, limit: object, seconds: object
) -> None:
    async def exercise() -> None:
        async with create_redis_client(settings) as client:
            store = RedisRateLimitStore(client)
            with patch.object(client, "execute_command") as command:
                with pytest.raises(IdentityValidationError):
                    await store.consume(
                        key=cast(str, key),
                        max_requests=cast(int, limit),
                        window_seconds=cast(int, seconds),
                    )
                command.assert_not_called()

    run(exercise())


def _assert_retained_ttl(
    previous_ttl: int, current_ttl: int, started_ns: int, observed_ns: int
) -> None:
    # Bracket both Redis observations with local monotonic timestamps. The
    # elapsed interval includes command latency and scheduling; allow 2 ms
    # for integer-millisecond observations, not an arbitrary smaller window.
    elapsed_ms = ceil((observed_ns - started_ns) / 1_000_000)
    assert 0 < current_ttl <= previous_ttl
    assert current_ttl >= previous_ttl - elapsed_ms - 2


def _assert_inquiry_retry(
    error: RateLimitExceededError, before_ttl: int, after_ttl: int
) -> None:
    assert error.action is RateLimitAction.INQUIRY_CREATE
    assert error.limit == 10
    # The script observes the remaining TTL between these two Redis reads.
    assert (
        ceil(after_ttl / 1000) <= error.retry_after_seconds <= ceil(before_ttl / 1000)
    )


def test_initial_inquiry_admission_real_fixed_window(
    settings: RedisSettings, actor: TrustedTelegramIdentity
) -> None:
    """The actual admission service consumes the real, isolated Redis counter."""
    from datetime import UTC, datetime
    from uuid import UUID

    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId
    from marketplace.inquiries.application.initial_inquiry_admission import (
        InitialInquiryAdmission,
    )
    from marketplace.inquiries.application.initial_inquiry_inputs import (
        InitialInquiryInput,
    )
    from marketplace.inquiries.domain.initial_inquiry import InquirySubmissionKey
    from marketplace.listings.domain.values import ListingId

    other_actor = TrustedTelegramIdentity(
        TelegramUserId(actor.telegram_user_id.value + 1)
    )
    action = RateLimitAction.INQUIRY_CREATE

    class Access:
        async def may_initiate_inquiry(self, user_id: UserId) -> bool:
            return True

    class Identities:
        async def get_by_telegram_user_id(
            self, key: TelegramUserId, /
        ) -> RegisteredUser:
            stamp = datetime(2026, 1, 1, tzinfo=UTC)
            return RegisteredUser(
                user_id=UserId(UUID(int=key.value)),
                telegram_identity=TrustedTelegramIdentity(key),
                display_name="Example",
                terms_acceptance=TermsOfServiceAcceptance("t1", stamp),
                privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("p1", stamp),
            )

    def command(who: TrustedTelegramIdentity) -> InitialInquiryInput:
        return InitialInquiryInput.from_raw(
            actor=who,
            listing_id=ListingId(UUID(int=3)),
            text="Example",
            submission_key=InquirySubmissionKey("example"),
        )

    async def exercise() -> None:
        key = rate_limit_key(action, actor)
        sibling = rate_limit_key(action, other_actor)
        distinct = rate_limit_key(RateLimitAction.DIRECT_CONTACT_DISCLOSE, actor)
        async with (
            window(settings, key) as client,
            window(settings, sibling),
            window(settings, distinct),
        ):
            store = RedisRateLimitStore(client)
            service = InitialInquiryAdmission(
                identities=Identities(),
                access=Access(),
                store=store,
                required_versions=RequiredLegalVersions("t1", "p1"),
            )
            cmd = command(actor)
            internal = UserId(UUID(int=actor.telegram_user_id.value))
            initial_start = monotonic_ns()
            assert await service.admit(cmd) == internal
            ttl = await client.execute_command("PTTL", key)
            _assert_retained_ttl(3_600_000, ttl, initial_start, monotonic_ns())
            # A shortened synthetic deadline distinguishes preserving expiry
            # from resetting it. Verify the deadline itself before the burst.
            shortened_start = monotonic_ns()
            assert await client.execute_command("PEXPIRE", key, 120_000)
            before_start = monotonic_ns()
            before_ttl = await client.execute_command("PTTL", key)
            _assert_retained_ttl(120_000, before_ttl, shortened_start, monotonic_ns())
            results = await gather(
                *(service.admit(cmd) for _ in range(19)), return_exceptions=True
            )
            after_ttl = await client.execute_command("PTTL", key)
            _assert_retained_ttl(before_ttl, after_ttl, before_start, monotonic_ns())
            assert results.count(internal) == 9
            denials = [r for r in results if type(r) is RateLimitExceededError]
            assert len(denials) == 10
            for denial in denials:
                _assert_inquiry_retry(denial, before_ttl, after_ttl)
            assert await client.execute_command("GET", key) == "20"
            assert await service.admit(command(other_actor)) == UserId(
                UUID(int=other_actor.telegram_user_id.value)
            )
            assert (
                await PreventiveRateLimitService(store).enforce(
                    actor=actor, action=RateLimitAction.DIRECT_CONTACT_DISCLOSE
                )
            ).remaining == 9
            assert await client.execute_command("GET", sibling) == "1"
            assert await client.execute_command("GET", distinct) == "1"

    run(exercise())
