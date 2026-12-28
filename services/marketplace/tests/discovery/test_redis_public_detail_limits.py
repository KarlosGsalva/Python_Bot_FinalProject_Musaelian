"""Live isolated Redis HTTP integration tests for GET /api/v1/discovery/listings."""

import asyncio
import io
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import ceil
from secrets import randbelow
from socket import socket
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.application.detail import (
    DetailSnapshot,
    ListingDetail,
    PublicListingDetail,
)
from marketplace.discovery.application.search import PublicSearch
from marketplace.discovery.domain.criteria import SearchCriteria
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    GeoPoint,
    ListingLocation,
)
from marketplace.discovery.domain.matching import SearchCandidate
from marketplace.discovery.domain.results import (
    SearchPage,
    SearchRequest,
    SearchRow,
    SearchSort,
)
from marketplace.http.app import create_app
from marketplace.http.logging import configure_http_logging
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application.ports import IdentityUnitOfWork
from marketplace.identity.application.rate_limits import PreventiveRateLimitService
from marketplace.identity.application.service import IdentityService
from marketplace.identity.domain.legal import (
    PrivacyNoticeAcknowledgment,
    RequiredLegalVersions,
    TermsOfServiceAcceptance,
)
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)
from marketplace.identity.infrastructure.rate_limits import RedisRateLimitStore
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
)
from marketplace.redis.client import create_redis_client
from marketplace.redis.settings import RedisSettings

pytestmark = pytest.mark.redis

DETAIL_PREFIX = "/api/v1/discovery/listings"
SEARCH_ROUTE = "/api/v1/discovery/search"
GW_TOKEN = "secret-gw-redis-src09d-8811"
NTF_TOKEN = "secret-ntf-redis-src09d-8812"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
VERSIONS = RequiredLegalVersions("terms-v1", "privacy-v1")
CITY_UUID = UUID("00000000-0000-4000-8000-0000000000cd")
LISTING_A = ListingId(UUID("550e8400-e29b-41d4-a716-446655440001"))
LISTING_B = ListingId(UUID("550e8400-e29b-41d4-a716-446655440002"))
OWNER_ID = UserId(UUID("00000000-0000-4000-8000-000000000022"))
CITY = CityCatalogEntry(CityId(CITY_UUID), "RU", "Москва", "Москва")
POINT = GeoPoint(Decimal("55.751830"), Decimal("37.615720"))
SECRET_FILE_ID = "redis_private_file_id_771"
DRAFT = ListingDraft(
    listing_id=LISTING_A,
    owner_user_id=OWNER_ID,
    title="Camera",
    description="Compact rental camera",
    rental_terms="Return clean",
    category=ListingCategory.PHOTO_VIDEO,
    price=RentalPrice(Decimal("10.00"), Currency.RUB, RentalPeriodUnit.DAY),
    location=ListingLocation(CITY.city_id, POINT),
    contact_preferences=ListingContactPreferences(
        ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True
    ),
    photos=(SECRET_FILE_ID,),
    created_at=NOW,
    updated_at=NOW + timedelta(minutes=5),
)
LISTING = ModerationListing(DRAFT, ListingStatus.APPROVED, 1, 1, is_active=True)
SEARCH_ROW_CANDIDATE = SearchCandidate(
    ListingAvailabilityState(LISTING_A, ListingStatus.APPROVED, 1, 1, True),
    "Camera",
    "Compact rental camera",
    RentalPrice(Decimal("10.00"), Currency.RUB, RentalPeriodUnit.DAY),
    ListingLocation(CITY.city_id, POINT),
)


def _fresh_actor() -> TrustedTelegramIdentity:
    return TrustedTelegramIdentity(
        TelegramUserId(1 + randbelow(2**52 - 1)), "redis_detail_actor"
    )


def _detail_key(actor: TrustedTelegramIdentity) -> str:
    return f"marketplace:rl:listing_detail:{actor.telegram_user_id.value}"


def _search_key(actor: TrustedTelegramIdentity) -> str:
    return f"marketplace:rl:listing_search:{actor.telegram_user_id.value}"


def _radius_key(actor: TrustedTelegramIdentity) -> str:
    return f"marketplace:rl:listing_radius_search:{actor.telegram_user_id.value}"


def _user_for(actor: TrustedTelegramIdentity) -> RegisteredUser:
    return RegisteredUser(
        user_id=UserId(UUID(int=actor.telegram_user_id.value)),
        telegram_identity=actor,
        display_name="Redis Detail Viewer",
        terms_acceptance=TermsOfServiceAcceptance("terms-v1", NOW),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("privacy-v1", NOW),
    )


def _snapshot_for(listing_id: ListingId) -> DetailSnapshot:
    draft = replace(DRAFT, listing_id=listing_id)
    return DetailSnapshot(replace(LISTING, draft=draft), CITY, False)


@asynccontextmanager
async def _redis_window(
    redis_settings: RedisSettings, *actors: TrustedTelegramIdentity
) -> AsyncGenerator[Redis]:
    keys = [
        fn(actor) for actor in actors for fn in (_detail_key, _search_key, _radius_key)
    ]
    assert len(set(keys)) == len(keys)
    async with create_redis_client(redis_settings) as client:
        for key in keys:
            assert await client.execute_command("PTTL", key) == -2
        try:
            yield client
        finally:
            await client.execute_command("DEL", *keys)
            for key in keys:
                assert await client.execute_command("PTTL", key) == -2


class _InstrumentedLazyPorts:
    def __init__(self, users: dict[int, RegisteredUser | None]) -> None:
        self.users = users
        self.allowed = True
        self.missing_ids: set[ListingId] = set()
        self.session_creations = 0
        self.calls: list[str] = []

    def new_detail_request(self) -> _DetailRequestPorts:
        return _DetailRequestPorts(self)

    def new_search_request(self) -> _SearchRequestPorts:
        return _SearchRequestPorts(self)


class _BaseRequestPorts:
    def __init__(self, parent: _InstrumentedLazyPorts) -> None:
        self._parent = parent
        self._opened = False

    def _open(self) -> None:
        if not self._opened:
            self._opened = True
            self._parent.session_creations += 1

    async def get_by_telegram_user_id(
        self, actor_id: TelegramUserId
    ) -> RegisteredUser | None:
        self._open()
        self._parent.calls.append("identity")
        return self._parent.users.get(actor_id.value)


class _DetailRequestPorts(_BaseRequestPorts):
    async def may_view_detail(self, user_id: UserId, listing_id: ListingId) -> bool:
        self._parent.calls.append("access")
        return self._parent.allowed

    async def fetch(self, listing_id: ListingId) -> DetailSnapshot | None:
        self._open()
        self._parent.calls.append("query")
        if listing_id in self._parent.missing_ids:
            return None
        return _snapshot_for(listing_id)


class _SearchRequestPorts(_BaseRequestPorts):
    async def may_search(self, user_id: UserId) -> bool:
        self._parent.calls.append("search_access")
        return self._parent.allowed

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        return CITY if city_id == CITY.city_id else None

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        raise AssertionError("list_active must not be called")

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]:
        self._open()
        self._parent.calls.append("query")
        radius = request.criteria.radius
        distance = radius.search_center.distance_m_to(POINT) if radius else None
        row = SearchRow(
            SEARCH_ROW_CANDIDATE,
            ListingCategory.PHOTO_VIDEO,
            NOW,
            CITY,
            False,
            1,
            distance,
        )
        return request.fetch_matches([row])


class _LiveRedisDetailRunner:
    def __init__(
        self, limits: PreventiveRateLimitService, ports: _InstrumentedLazyPorts
    ) -> None:
        self._limits = limits
        self._ports = ports

    async def execute(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: ListingId,
        claimed_telegram_user_id: int | None = None,
    ) -> ListingDetail | None:
        req = self._ports.new_detail_request()
        return await PublicListingDetail(
            identities=req,
            access=req,
            listings=req,
            limits=self._limits,
            required_versions=VERSIONS,
        ).execute(
            actor=actor,
            listing_id=listing_id,
            claimed_telegram_user_id=claimed_telegram_user_id,
        )


class _LiveRedisSearchRunner:
    def __init__(
        self, limits: PreventiveRateLimitService, ports: _InstrumentedLazyPorts
    ) -> None:
        self._limits = limits
        self._ports = ports

    async def execute(
        self,
        *,
        actor: TrustedTelegramIdentity,
        criteria: SearchCriteria,
        sort: SearchSort = SearchSort.NEWEST,
        limit: int = 5,
        offset: int = 0,
        claimed_telegram_user_id: int | None = None,
    ) -> SearchPage:
        req = self._ports.new_search_request()
        return await PublicSearch(
            identities=req,
            access=req,
            listings=req,
            catalog=CityCatalogService(req),
            limits=self._limits,
            required_versions=VERSIONS,
        ).execute(
            actor=actor,
            criteria=criteria,
            sort=sort,
            limit=limit,
            offset=offset,
            claimed_telegram_user_id=claimed_telegram_user_id,
        )


def _build_app(
    client: Redis, ports: _InstrumentedLazyPorts, logs: io.StringIO
) -> FastAPI:
    configure_http_logging(stream=logs)
    http_settings = MarketplaceHttpSettings(
        gateway_service_token=GW_TOKEN,
        required_legal_versions=VERSIONS,
        notification_service_token=NTF_TOKEN,
    )
    limits = PreventiveRateLimitService(RedisRateLimitStore(client))

    def unused_uow() -> IdentityUnitOfWork:
        raise AssertionError("identity UoW unused")

    async def ready() -> None:
        return None

    return create_app(
        settings=http_settings,
        identity_service=IdentityService(
            unused_uow,
            user_id_factory=lambda: UserId(UUID(int=1)),
            clock=lambda: NOW,
        ),
        uow_factory=unused_uow,
        readiness_check=ready,
        public_search_service=_LiveRedisSearchRunner(limits, ports),
        public_detail_service=_LiveRedisDetailRunner(limits, ports),
    )


def _detail_headers(
    actor: TrustedTelegramIdentity, *, token: str = GW_TOKEN
) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-Actor-Telegram-User-Id": str(actor.telegram_user_id.value),
    }


def _search_headers(actor: TrustedTelegramIdentity) -> dict[str, str]:
    return _detail_headers(actor) | {"Content-Type": "application/json"}


def _detail_url(listing_id: ListingId = LISTING_A) -> str:
    return f"{DETAIL_PREFIX}/{listing_id.value}"


def test_http_detail_30_of_60_boundary_non_sliding_ttl_actor_and_action_isolation(
    redis_settings: RedisSettings,
) -> None:
    actor_a, actor_b = _fresh_actor(), _fresh_actor()

    async def exercise() -> None:
        async with _redis_window(redis_settings, actor_a, actor_b) as client:
            ports = _InstrumentedLazyPorts(
                {
                    actor_a.telegram_user_id.value: _user_for(actor_a),
                    actor_b.telegram_user_id.value: _user_for(actor_b),
                }
            )
            ports.missing_ids.add(LISTING_B)
            app = _build_app(client, ports, io.StringIO())
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                key_a = _detail_key(actor_a)
                for idx in range(30):
                    target = LISTING_A if idx % 2 == 0 else LISTING_B
                    resp = await http.get(
                        _detail_url(target), headers=_detail_headers(actor_a)
                    )
                    assert resp.status_code == (200 if idx % 2 == 0 else 404)
                    assert resp.headers.get("Cache-Control") == "no-store"
                    if idx == 0:
                        initial_ttl = int(await client.execute_command("PTTL", key_a))
                        assert 55_000 <= initial_ttl <= 60_000
                        assert await client.execute_command("PEXPIRE", key_a, 22_350)

                assert ports.session_creations == 30
                assert await client.execute_command("GET", key_a) == "30"
                pttl_after_admits = int(await client.execute_command("PTTL", key_a))
                assert 0 < pttl_after_admits <= 22_350

                for expected_count in ("31", "32"):
                    before = int(await client.execute_command("PTTL", key_a))
                    assert 0 < before <= 22_350
                    denied = await http.get(
                        _detail_url(LISTING_A), headers=_detail_headers(actor_a)
                    )
                    after = int(await client.execute_command("PTTL", key_a))
                    assert denied.status_code == 429
                    assert denied.headers.get("Cache-Control") == "no-store"
                    assert denied.json()["error"]["code"] == "RATE_LIMITED"
                    retry_after = int(denied.headers["Retry-After"])
                    assert 0 < after <= before
                    assert ceil(after / 1000) <= retry_after <= ceil(before / 1000)
                    assert retry_after < 60
                    assert await client.execute_command("GET", key_a) == expected_count

                assert ports.session_creations == 30

                # Actor isolation: separate actor has full independent detail quota.
                other = await http.get(
                    _detail_url(LISTING_A), headers=_detail_headers(actor_b)
                )
                assert other.status_code == 200
                assert await client.execute_command("GET", _detail_key(actor_b)) == "1"

                # Action isolation: search and radius counters remain independent.
                plain = await http.post(
                    SEARCH_ROUTE, content=b"{}", headers=_search_headers(actor_a)
                )
                radius_body = json.dumps(
                    {
                        "radius": {
                            "latitude": "55.751830",
                            "longitude": "37.615720",
                            "radius_km": 3,
                        }
                    }
                )
                radius = await http.post(
                    SEARCH_ROUTE, content=radius_body, headers=_search_headers(actor_a)
                )
                assert plain.status_code == 200 and radius.status_code == 200
                assert await client.execute_command("GET", _search_key(actor_a)) == "1"
                assert await client.execute_command("GET", _radius_key(actor_a)) == "1"

    asyncio.run(exercise())


def test_http_detail_concurrent_burst_enforces_exact_30_admission(
    redis_settings: RedisSettings,
) -> None:
    actor = _fresh_actor()

    async def exercise() -> None:
        async with _redis_window(redis_settings, actor) as client:
            ports = _InstrumentedLazyPorts(
                {actor.telegram_user_id.value: _user_for(actor)}
            )
            app = _build_app(client, ports, io.StringIO())
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                url = _detail_url(LISTING_A)
                hdrs = _detail_headers(actor)
                responses = await asyncio.gather(
                    *(http.get(url, headers=hdrs) for _ in range(38))
                )
                codes = sorted(r.status_code for r in responses)
                assert codes == [200] * 30 + [429] * 8
                for resp in responses:
                    assert resp.headers.get("Cache-Control") == "no-store"
                    if resp.status_code == 429:
                        assert resp.json()["error"]["code"] == "RATE_LIMITED"
                        assert 1 <= int(resp.headers["Retry-After"]) <= 60
                assert ports.session_creations == 30
                assert await client.execute_command("GET", _detail_key(actor)) == "38"

    asyncio.run(exercise())


def test_http_detail_window_expiry_and_redis_outage_recovery_with_zero_db_sessions(
    redis_settings: RedisSettings,
) -> None:
    actor = _fresh_actor()

    async def exercise() -> None:
        async with _redis_window(redis_settings, actor) as client:
            ports = _InstrumentedLazyPorts(
                {actor.telegram_user_id.value: _user_for(actor)}
            )
            logs = io.StringIO()
            app = _build_app(client, ports, logs)
            url = _detail_url(LISTING_A)
            hdrs = _detail_headers(actor)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                for _ in range(30):
                    assert (await http.get(url, headers=hdrs)).status_code == 200
                assert (await http.get(url, headers=hdrs)).status_code == 429
                assert ports.session_creations == 30

                key = _detail_key(actor)
                assert await client.execute_command("PEXPIRE", key, 120) == 1
                for _ in range(40):
                    if await client.execute_command("PTTL", key) == -2:
                        break
                    await asyncio.sleep(0.05)
                assert await client.execute_command("PTTL", key) == -2
                recovered = await http.get(url, headers=hdrs)
                assert recovered.status_code == 200
                assert await client.execute_command("GET", key) == "1"
                restored_ttl = int(await client.execute_command("PTTL", key))
                assert 55_000 <= restored_ttl <= 60_000
                assert ports.session_creations == 31

            with socket() as reserved:
                reserved.bind(("127.0.0.1", 0))
                dead_port = reserved.getsockname()[1]
                outage_ports = _InstrumentedLazyPorts(
                    {actor.telegram_user_id.value: _user_for(actor)}
                )
                outage_logs = io.StringIO()
                async with Redis(
                    host="127.0.0.1",
                    port=dead_port,
                    retry=Retry(NoBackoff(), 0),
                    socket_connect_timeout=0.5,
                    socket_timeout=0.5,
                ) as dead_client:
                    dead_app = _build_app(dead_client, outage_ports, outage_logs)
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=dead_app),
                        base_url="http://test",
                    ) as dead_http:
                        outage = await dead_http.get(url, headers=hdrs)
                        assert outage.status_code == 503
                        assert outage.headers.get("Cache-Control") == "no-store"
                        assert outage.json()["error"]["code"] == "UNAVAILABLE"
                        for secret in (
                            SECRET_FILE_ID,
                            "127.0.0.1",
                            str(dead_port),
                            GW_TOKEN,
                        ):
                            assert secret not in outage.text
                            assert secret not in outage_logs.getvalue()
                        assert outage_ports.session_creations == 0

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                resumed = await http.get(url, headers=hdrs)
                assert resumed.status_code == 200

    asyncio.run(exercise())


def test_http_detail_pre_quota_invalid_zero_charge_and_post_quota_denials_charge(
    redis_settings: RedisSettings,
) -> None:
    actor = _fresh_actor()
    valid_user = _user_for(actor)

    async def exercise() -> None:
        async with _redis_window(redis_settings, actor) as client:
            ports = _InstrumentedLazyPorts({actor.telegram_user_id.value: valid_user})
            app = _build_app(client, ports, io.StringIO())
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                pre_checks = (
                    (
                        _detail_url(LISTING_A),
                        {"X-Actor-Telegram-User-Id": str(actor.telegram_user_id.value)},
                        None,
                        401,
                    ),
                    (
                        _detail_url(LISTING_A),
                        {"Authorization": f"Bearer {NTF_TOKEN}"},
                        None,
                        403,
                    ),
                    (
                        f"{DETAIL_PREFIX}/{str(LISTING_A.value).upper()}",
                        _detail_headers(actor),
                        None,
                        400,
                    ),
                    (
                        f"{_detail_url(LISTING_A)}?extra=1",
                        _detail_headers(actor),
                        None,
                        400,
                    ),
                    (
                        _detail_url(LISTING_A),
                        _detail_headers(actor),
                        b"{}",
                        400,
                    ),
                )
                for url, headers, body, expected_status in pre_checks:
                    resp = await http.request("GET", url, headers=headers, content=body)
                    assert resp.status_code == expected_status
                    assert resp.headers.get("Cache-Control") == "no-store"
                assert await client.execute_command("PTTL", _detail_key(actor)) == -2
                assert ports.session_creations == 0

                # 1. 404 UNREGISTERED charges +1 quota.
                ports.users[actor.telegram_user_id.value] = None
                ports.calls.clear()
                r1 = await http.get(
                    _detail_url(LISTING_A), headers=_detail_headers(actor)
                )
                assert r1.status_code == 404
                assert r1.json()["error"]["code"] == "UNREGISTERED"
                assert await client.execute_command("GET", _detail_key(actor)) == "1"
                assert ports.calls == ["identity"]

                # 2. 403 LEGAL_RECORDS_REQUIRED charges +1 quota.
                ports.users[actor.telegram_user_id.value] = replace(
                    valid_user, terms_acceptance=None
                )
                ports.calls.clear()
                r2 = await http.get(
                    _detail_url(LISTING_A), headers=_detail_headers(actor)
                )
                assert r2.status_code == 403
                assert r2.json()["error"]["code"] == "LEGAL_RECORDS_REQUIRED"
                assert await client.execute_command("GET", _detail_key(actor)) == "2"
                assert ports.calls == ["identity"]

                # 3. 403 FORBIDDEN charges +1 quota.
                ports.users[actor.telegram_user_id.value] = valid_user
                ports.allowed = False
                ports.calls.clear()
                r3 = await http.get(
                    _detail_url(LISTING_A), headers=_detail_headers(actor)
                )
                assert r3.status_code == 403
                assert r3.json()["error"]["code"] == "FORBIDDEN"
                assert await client.execute_command("GET", _detail_key(actor)) == "3"
                assert ports.calls == ["identity", "access"]

                # 4. 404 NOT_FOUND charges +1 quota.
                ports.allowed = True
                ports.missing_ids.add(LISTING_B)
                ports.calls.clear()
                r4 = await http.get(
                    _detail_url(LISTING_B), headers=_detail_headers(actor)
                )
                assert r4.status_code == 404
                assert r4.json()["error"]["code"] == "NOT_FOUND"
                assert await client.execute_command("GET", _detail_key(actor)) == "4"
                assert ports.calls == ["identity", "access", "query"]

    asyncio.run(exercise())
