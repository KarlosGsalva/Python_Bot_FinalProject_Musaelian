"""Listing submission HTTP quota and failure contracts against Redis 7.4."""

import os
from asyncio import gather, run
from pathlib import Path
from runpy import run_path
from secrets import randbelow
from socket import socket
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from marketplace.identity.domain.rate_limits import RateLimitAction, rate_limit_key
from marketplace.identity.domain.values import TelegramUserId, TrustedTelegramIdentity
from marketplace.identity.infrastructure.rate_limits import RedisRateLimitStore
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.values import ListingId
from marketplace.redis.client import create_redis_client
from marketplace.redis.settings import RedisSettings

pytestmark = pytest.mark.redis
SUPPORT = run_path(str(Path(__file__).with_name("test_moderation_http.py")))
Scenario = SUPPORT["Scenario"]
submission_path = SUPPORT["submission_path"]
assert_error = SUPPORT["assert_error"]
ENTER = "/api/v1/identity/enter"
PROFILE = "/api/v1/identity/me/profile"


@pytest.fixture
def settings() -> RedisSettings:
    url = os.environ.get("MARKETPLACE_TEST_REDIS_URL")
    if url is None:
        pytest.skip("MARKETPLACE_TEST_REDIS_URL is unset")
    parsed = urlsplit(url)
    if (
        parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username != "marketplace_rl"
    ):
        pytest.fail("Expected a loopback Marketplace Redis test URL", pytrace=False)
    return RedisSettings(url)


def new_actor() -> TrustedTelegramIdentity:
    return TrustedTelegramIdentity(TelegramUserId(1000 + randbelow(2**52)))


def assert_limited(response: httpx.Response) -> None:
    assert_error(response, 429, "RATE_LIMITED")
    assert 1 <= int(response.headers["Retry-After"]) <= 3600


@pytest.mark.parametrize("supermoderator", [False, True])
def test_sequential_listing_quota_is_independent_of_identity(
    settings: RedisSettings, supermoderator: bool
) -> None:
    actor = new_actor()
    listing_key = rate_limit_key(RateLimitAction.LISTING_SUBMIT, actor)
    enter_key = rate_limit_key(RateLimitAction.IDENTITY_ENTER, actor)
    profile_key = rate_limit_key(RateLimitAction.IDENTITY_PROFILE_UPDATE, actor)
    scenario = Scenario(actor.telegram_user_id.value, supermoderator=supermoderator)
    draft_ids = [scenario.add_draft(ListingId(uuid4())).listing_id for _ in range(11)]
    denied_draft = scenario.store.listings[draft_ids[-1]]

    async def exercise() -> None:
        async with (
            create_redis_client(settings) as redis,
            scenario.client(RedisRateLimitStore(redis)) as client,
        ):
            try:
                entry = await client.post(ENTER)
                assert (
                    entry.status_code == 200
                    and entry.json()["state"] == "REGISTERED_CURRENT"
                )
                assert entry.json()["user"]["is_super_moderator"] is supermoderator
                assert (
                    await client.patch(PROFILE, json={"display_name": "New name"})
                ).status_code == 200
                assert await redis.execute_command("PTTL", listing_key) == -2

                for listing_id in draft_ids[:-1]:
                    result = await client.post(submission_path(listing_id))
                    assert result.status_code == 201, result.text
                    assert result.json()["listing"]["listing_id"] == str(
                        listing_id.value
                    )

                assert_limited(await client.post(submission_path(draft_ids[-1])))
                assert await redis.execute_command("GET", listing_key) == "11"
                assert 0 < await redis.execute_command("PTTL", listing_key) <= 3600000
                assert (await client.post(ENTER)).status_code == 200
                assert (
                    await client.patch(PROFILE, json={"display_name": "Newer name"})
                ).status_code == 200
                assert await redis.execute_command("GET", listing_key) == "11"
                assert await redis.execute_command("GET", enter_key) == "2"
                assert await redis.execute_command("GET", profile_key) == "2"
            finally:
                await redis.execute_command("DEL", listing_key, enter_key, profile_key)

    run(exercise())
    assert scenario.store.commits == scenario.save_attempts == 10
    assert scenario.store.writes == 20
    assert len(scenario.store.submissions) == 10
    assert {s.listing_id for s in scenario.store.submissions.values()} == set(
        draft_ids[:-1]
    )
    assert scenario.store.listings[draft_ids[-1]] == denied_draft
    assert denied_draft.status is ListingStatus.DRAFT


def test_concurrent_distinct_drafts_share_the_atomic_listing_quota(
    settings: RedisSettings,
) -> None:
    actor = new_actor()
    key = rate_limit_key(RateLimitAction.LISTING_SUBMIT, actor)
    scenario = Scenario(actor.telegram_user_id.value)
    drafts = [scenario.add_draft(ListingId(uuid4())) for _ in range(16)]

    async def exercise() -> list[httpx.Response]:
        async with (
            create_redis_client(settings) as redis,
            scenario.client(RedisRateLimitStore(redis)) as client,
        ):
            try:
                responses = await gather(
                    *(
                        client.post(submission_path(draft.listing_id))
                        for draft in drafts
                    )
                )
                assert await redis.execute_command("GET", key) == str(len(drafts))
                return responses
            finally:
                await redis.execute_command("DEL", key)

    accepted = set()
    for draft, response in zip(drafts, run(exercise()), strict=True):
        if response.status_code == 201:
            accepted.add(draft.listing_id)
            assert (
                scenario.store.listings[draft.listing_id].status
                is ListingStatus.PENDING_MODERATION
            )
        else:
            assert_limited(response)
            assert scenario.store.listings[draft.listing_id] == draft
            assert draft.status is ListingStatus.DRAFT
    assert len(accepted) == scenario.store.commits == scenario.save_attempts == 10
    assert scenario.store.writes == 20
    assert len(scenario.store.submissions) == 10
    assert {s.listing_id for s in scenario.store.submissions.values()} == accepted


def test_listing_submission_fails_closed_when_redis_is_unreachable(
    settings: RedisSettings,
) -> None:
    scenario = Scenario()
    listing = scenario.add_draft()

    async def exercise() -> None:
        async with create_redis_client(settings) as healthy:
            assert await healthy.ping()
        with socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
            unavailable_url = (
                f"redis://marketplace_rl:fixture-secret@127.0.0.1:{port}/0"
            )
            async with (
                Redis.from_url(
                    unavailable_url,
                    retry=Retry(NoBackoff(), 0),
                    socket_connect_timeout=1,
                ) as redis,
                scenario.client(RedisRateLimitStore(redis)) as client,
            ):
                result = await client.post(submission_path(listing.listing_id))
        assert_error(result, 503, "UNAVAILABLE")
        for secret in (unavailable_url, "fixture-secret", "127.0.0.1", "Traceback"):
            assert secret not in result.text

    run(exercise())
    scenario.assert_no_changes({listing.listing_id: listing})
    assert scenario.save_attempts == 0
