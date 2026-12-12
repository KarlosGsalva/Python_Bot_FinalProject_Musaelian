"""Direct authenticated Identity requests against the Redis preventive limiter."""

import os
from asyncio import run
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from secrets import randbelow
from socket import socket
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import pytest
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from marketplace.http.app import create_app
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.ports import IdentityUnitOfWork
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.rate_limits import RateLimitAction, rate_limit_key
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.identity.infrastructure.rate_limits import RedisRateLimitStore
from marketplace.redis.client import create_redis_client
from marketplace.redis.settings import RedisSettings

pytestmark = pytest.mark.redis
ENTER = "/api/v1/identity/enter"
REGISTER = "/api/v1/identity/register"
ME = "/api/v1/identity/me"
PROFILE = f"{ME}/profile"
LEGAL = f"{ME}/legal-records"
DISCLOSURE = f"{ME}/direct-contact-disclosure"
GRANT = {"action": "GRANTED", "version": "v1"}
UPDATES = [
    ("PATCH", PROFILE, {"display_name": "Denied"}),
    ("PUT", LEGAL, {"accepted_terms_version": None}),
    ("POST", DISCLOSURE, {"action": "WITHDRAWN", "version": "v1"}),
]
BODY = {
    "display_name": "Ada",
    "accepted_terms_version": "terms",
    "acknowledged_privacy_notice_version": "privacy",
}


def memory_db() -> IdentityUnitOfWork:
    memory = Path(__file__).parents[1] / "identity" / "in_memory.py"
    return run_path(str(memory))["InMemoryIdentityUnitOfWork"]()


def client_for(
    redis: Redis, actor: TrustedTelegramIdentity, db: IdentityUnitOfWork
) -> httpx.AsyncClient:
    service = IdentityService(
        lambda: db,
        user_id_factory=lambda: UserId(UUID(int=1)),
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
        rate_limiter=PreventiveRateLimitService(RedisRateLimitStore(redis)),
    )

    async def ready() -> None:
        pass

    app = create_app(
        settings=MarketplaceHttpSettings(
            "test", RequiredLegalVersions("terms", "privacy")
        ),
        identity_service=service,
        uow_factory=lambda: db,
        readiness_check=ready,
    )
    return httpx.AsyncClient(
        base_url="http://test",
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        headers={
            "Authorization": "Bearer test",
            "X-Actor-Telegram-User-Id": str(actor.telegram_user_id.value),
        },
    )


@pytest.fixture
def settings() -> RedisSettings:
    url = os.environ.get("MARKETPLACE_TEST_REDIS_URL")
    if url is None:
        pytest.skip("MARKETPLACE_TEST_REDIS_URL is unset")
    config = RedisSettings(url)
    if urlsplit(url).hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("Expected a loopback Marketplace Redis test URL", pytrace=False)
    return config


def test_direct_registration_and_enter_limits(settings: RedisSettings) -> None:
    actor = TrustedTelegramIdentity(TelegramUserId(1 + randbelow(2**52 - 1)))
    register = rate_limit_key(RateLimitAction.IDENTITY_REGISTER, actor)
    enter = rate_limit_key(RateLimitAction.IDENTITY_ENTER, actor)

    async def exercise() -> None:
        async with (
            create_redis_client(settings) as redis,
            client_for(redis, actor, memory_db()) as client,
        ):
            for key in (register, enter):
                assert await redis.execute_command("PTTL", key) == -2
            try:
                for status in (201, 409, 409, 409, 409):
                    assert (
                        await client.post(REGISTER, json=BODY)
                    ).status_code == status
                denied = await client.post(REGISTER, json=BODY)
                assert denied.status_code == 429
                assert denied.json()["error"]["code"] == "RATE_LIMITED"
                assert 1 <= int(denied.headers["Retry-After"]) <= 60
                result = await client.post(ENTER, json={})
                assert result.json()["state"] == "REGISTERED_CURRENT"
                assert await redis.execute_command("GET", register) == "6"
                assert await redis.execute_command("GET", enter) == "1"
            finally:
                await redis.execute_command("DEL", register, enter)

    run(exercise())


async def assert_denied_updates(
    client: httpx.AsyncClient, status: int, code: str
) -> None:
    before = await client.get(ME)
    assert before.status_code == 200
    for method, path, body in UPDATES:
        result = await client.request(method, path, json=body)
        assert result.status_code == status and result.json()["error"]["code"] == code
        if status == 429:
            assert 1 <= int(result.headers["Retry-After"]) <= 60
        assert (await client.get(ME)).json() == before.json()


def test_profile_and_shared_consent_limits(settings: RedisSettings) -> None:
    actor = TrustedTelegramIdentity(TelegramUserId(1 + randbelow(2**52 - 1)))
    register = rate_limit_key(RateLimitAction.IDENTITY_REGISTER, actor)
    profile = rate_limit_key(RateLimitAction.IDENTITY_PROFILE_UPDATE, actor)
    consent = rate_limit_key(RateLimitAction.IDENTITY_CONSENT_UPDATE, actor)

    async def exercise() -> None:
        async with (
            create_redis_client(settings) as redis,
            client_for(redis, actor, memory_db()) as client,
        ):
            for key in (register, profile, consent):
                assert await redis.execute_command("PTTL", key) == -2
            try:
                assert (await client.post(REGISTER, json=BODY)).status_code == 201
                for i in range(10):
                    change = {"display_name": str(i)}
                    assert (await client.patch(PROFILE, json=change)).status_code == 200
                    if i % 2:
                        result = await client.post(DISCLOSURE, json=GRANT)
                    else:
                        record = {"accepted_terms_version": f"terms-{i}"}
                        result = await client.put(LEGAL, json=record)
                    assert result.status_code == 200
                for key in (profile, consent):
                    assert await redis.execute_command("GET", key) == "10"
                    assert 0 < await redis.execute_command("PTTL", key) <= 60000
                await assert_denied_updates(client, 429, "RATE_LIMITED")
            finally:
                await redis.execute_command("DEL", register, profile, consent)

    run(exercise())


def test_unreachable_redis() -> None:
    actor = TrustedTelegramIdentity(TelegramUserId(42))

    async def exercise() -> None:
        with socket() as reserved:
            db = memory_db()
            reserved.bind(("127.0.0.1", 0))
            async with (
                Redis(
                    host="127.0.0.1",
                    port=reserved.getsockname()[1],
                    username="marketplace_rl",
                    retry=Retry(NoBackoff(), 0),
                ) as redis,
                client_for(redis, actor, db) as client,
            ):
                result = await client.post(REGISTER, json=BODY)
                assert result.status_code == 503
                assert result.json()["error"]["code"] == "UNAVAILABLE"
                assert "127.0.0.1" not in result.text
                response = await client.post(ENTER)
                assert response.status_code == 200
                assert response.json() == {"state": "UNREGISTERED", "user": None}
                seed = IdentityService(
                    lambda: db,
                    user_id_factory=lambda: UserId(UUID(int=1)),
                    clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
                )
                await seed.register(
                    actor=actor,
                    required_versions=RequiredLegalVersions("terms", "privacy"),
                    display_name=BODY["display_name"],
                    accepted_terms_version=BODY["accepted_terms_version"],
                    acknowledged_privacy_notice_version=BODY[
                        "acknowledged_privacy_notice_version"
                    ],
                )
                await assert_denied_updates(client, 503, "UNAVAILABLE")

    run(exercise())
