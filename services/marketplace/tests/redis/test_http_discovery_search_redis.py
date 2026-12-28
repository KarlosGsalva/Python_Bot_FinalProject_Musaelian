"""Live isolated Redis HTTP integration tests for POST /api/v1/discovery/search."""

import asyncio
import io
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from secrets import randbelow
from socket import socket
from typing import cast
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.application.search import PublicSearch
from marketplace.discovery.domain.city_matching import CityFilter
from marketplace.discovery.domain.criteria import SearchCriteria
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    CityStatus,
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
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import ListingCategory, ListingId
from marketplace.redis.client import create_redis_client
from marketplace.redis.settings import RedisSettings

pytestmark = pytest.mark.redis

ROUTE = "/api/v1/discovery/search"
GW_TOKEN = "secret-gw-redis-src09c-8811"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
VERSIONS = RequiredLegalVersions("terms-v1", "privacy-v1")
CITY_UUID = UUID("00000000-0000-4000-8000-0000000000cd")
CITY = CityCatalogEntry(CityId(CITY_UUID), "RU", "Москва", "Москва")
LISTING_POINT = GeoPoint(Decimal("55.751830"), Decimal("37.615720"))
SECRET_KEYWORD = "redis_private_kw_441"
ROW = SearchCandidate(
    ListingAvailabilityState(
        ListingId(UUID("00000000-0000-4000-8000-0000000000ef")),
        ListingStatus.APPROVED,
        1,
        1,
        True,
    ),
    "Camera",
    f"Private description {SECRET_KEYWORD}",
    RentalPrice(Decimal("10.00"), Currency.RUB, RentalPeriodUnit.DAY),
    ListingLocation(CITY.city_id, LISTING_POINT),
)


def _fresh_actor() -> TrustedTelegramIdentity:
    return TrustedTelegramIdentity(
        TelegramUserId(1 + randbelow(2**52 - 1)), "redis_actor"
    )


def _plain_key(actor: TrustedTelegramIdentity) -> str:
    return f"marketplace:rl:listing_search:{actor.telegram_user_id.value}"


def _radius_key(actor: TrustedTelegramIdentity) -> str:
    return f"marketplace:rl:listing_radius_search:{actor.telegram_user_id.value}"


def _user_for(actor: TrustedTelegramIdentity) -> RegisteredUser:
    return RegisteredUser(
        user_id=UserId(UUID(int=actor.telegram_user_id.value)),
        telegram_identity=actor,
        display_name="Redis Viewer",
        terms_acceptance=TermsOfServiceAcceptance("terms-v1", NOW),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("privacy-v1", NOW),
    )


@asynccontextmanager
async def _redis_window(
    settings: RedisSettings, *actors: TrustedTelegramIdentity
) -> AsyncGenerator[Redis]:
    keys = [fn(actor) for actor in actors for fn in (_plain_key, _radius_key)]
    assert len(set(keys)) == len(keys)
    async with create_redis_client(settings) as client:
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
        self.city: CityCatalogEntry | None = CITY
        self.session_creations = 0
        self.calls: list[str] = []

    def new_request(self) -> _RequestPorts:
        return _RequestPorts(self)


class _RequestPorts:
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

    async def may_search(self, user_id: UserId) -> bool:
        self._parent.calls.append("access")
        return self._parent.allowed

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        self._open()
        self._parent.calls.append("city")
        return self._parent.city

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        raise AssertionError("list_active must not be called")

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]:
        self._open()
        self._parent.calls.append("query")
        if request.criteria.city_id is not None and self._parent.city is not None:
            CityFilter.from_active_city(self._parent.city)
        radius = request.criteria.radius
        point = ROW.location.coordinates
        distance = (
            radius.search_center.distance_m_to(point) if radius and point else None
        )
        row = SearchRow(ROW, ListingCategory.PHOTO_VIDEO, NOW, CITY, False, 1, distance)
        return request.fetch_matches([row])


class _LiveRedisRunner:
    def __init__(self, client: Redis, ports: _InstrumentedLazyPorts) -> None:
        self._limits = PreventiveRateLimitService(RedisRateLimitStore(client))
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
        req = self._ports.new_request()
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
        gateway_service_token=GW_TOKEN, required_legal_versions=VERSIONS
    )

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
        public_search_service=_LiveRedisRunner(client, ports),
    )


def _headers(actor: TrustedTelegramIdentity) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {GW_TOKEN}",
        "X-Actor-Telegram-User-Id": str(actor.telegram_user_id.value),
        "Content-Type": "application/json",
    }


def _radius_body(
    lat: str = "55.751830", lon: str = "37.615720", *, offset: int = 0
) -> dict[str, object]:
    return {
        "radius": {"latitude": lat, "longitude": lon, "radius_km": 3},
        "offset": offset,
    }


def test_http_disjoint_quotas_shifted_center_and_zero_db_session_on_429(
    settings: RedisSettings,
) -> None:
    actor_a, actor_b = _fresh_actor(), _fresh_actor()

    async def exercise() -> None:
        async with _redis_window(settings, actor_a, actor_b) as client:
            ports = _InstrumentedLazyPorts(
                {
                    actor_a.telegram_user_id.value: _user_for(actor_a),
                    actor_b.telegram_user_id.value: _user_for(actor_b),
                }
            )
            app = _build_app(client, ports, io.StringIO())
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                centers = (
                    ("55.751830", "37.615720"),
                    ("55.761830", "37.625720"),
                    ("55.741830", "37.605720"),
                    ("55.755000", "37.610000"),
                    ("55.748000", "37.620000"),
                )
                for idx, (lat, lon) in enumerate(centers):
                    resp = await http.post(
                        ROUTE,
                        content=json.dumps(_radius_body(lat, lon, offset=idx)),
                        headers=_headers(actor_a),
                    )
                    assert resp.status_code == 200
                assert ports.session_creations == 5
                assert await client.execute_command("GET", _radius_key(actor_a)) == "5"

                denied = await http.post(
                    ROUTE,
                    content=json.dumps(_radius_body("55.770000", "37.630000")),
                    headers=_headers(actor_a),
                )
                assert denied.status_code == 429
                assert denied.json()["error"]["code"] == "RATE_LIMITED"
                assert 1 <= int(denied.headers["Retry-After"]) <= 60
                assert ports.session_creations == 5

                for idx in range(30):
                    ok = await http.post(
                        ROUTE,
                        content=json.dumps({"offset": idx % 5}),
                        headers=_headers(actor_a),
                    )
                    assert ok.status_code == 200
                assert ports.session_creations == 35
                assert await client.execute_command("GET", _plain_key(actor_a)) == "30"

                plain_denied = await http.post(
                    ROUTE, content=json.dumps({"offset": 5}), headers=_headers(actor_a)
                )
                assert plain_denied.status_code == 429
                assert plain_denied.json()["error"]["code"] == "RATE_LIMITED"
                assert ports.session_creations == 35

                # Separate actor retains independent full quotas.
                other_rad = await http.post(
                    ROUTE, content=json.dumps(_radius_body()), headers=_headers(actor_b)
                )
                other_plain = await http.post(
                    ROUTE, content=b"{}", headers=_headers(actor_b)
                )
                assert other_rad.status_code == 200 and other_plain.status_code == 200
                assert ports.session_creations == 37

    asyncio.run(exercise())


def test_http_concurrent_burst_enforces_exact_quota_without_overshoot(
    settings: RedisSettings,
) -> None:
    actor = _fresh_actor()

    async def exercise() -> None:
        async with _redis_window(settings, actor) as client:
            ports = _InstrumentedLazyPorts(
                {actor.telegram_user_id.value: _user_for(actor)}
            )
            app = _build_app(client, ports, io.StringIO())
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                rad_res = await asyncio.gather(
                    *(
                        http.post(
                            ROUTE,
                            content=json.dumps(_radius_body()),
                            headers=_headers(actor),
                        )
                        for _ in range(12)
                    )
                )
                rad_codes = sorted(r.status_code for r in rad_res)
                assert rad_codes == [200] * 5 + [429] * 7
                assert ports.session_creations == 5
                assert await client.execute_command("GET", _radius_key(actor)) == "12"

                plain_res = await asyncio.gather(
                    *(
                        http.post(ROUTE, content=b"{}", headers=_headers(actor))
                        for _ in range(36)
                    )
                )
                plain_codes = sorted(r.status_code for r in plain_res)
                assert plain_codes == [200] * 30 + [429] * 6
                assert ports.session_creations == 35
                assert await client.execute_command("GET", _plain_key(actor)) == "36"

    asyncio.run(exercise())


def test_http_window_expiry_and_redis_outage_recovery_with_zero_db_sessions(
    settings: RedisSettings,
) -> None:
    actor = _fresh_actor()

    async def exercise() -> None:
        async with _redis_window(settings, actor) as client:
            ports = _InstrumentedLazyPorts(
                {actor.telegram_user_id.value: _user_for(actor)}
            )
            logs = io.StringIO()
            app = _build_app(client, ports, logs)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                for _ in range(5):
                    assert (
                        await http.post(
                            ROUTE,
                            content=json.dumps(_radius_body()),
                            headers=_headers(actor),
                        )
                    ).status_code == 200
                assert (
                    await http.post(
                        ROUTE,
                        content=json.dumps(_radius_body()),
                        headers=_headers(actor),
                    )
                ).status_code == 429
                assert ports.session_creations == 5

                # Expire the live key naturally and verify window reset.
                key = _radius_key(actor)
                assert await client.execute_command("PEXPIRE", key, 120) == 1
                for _ in range(40):
                    if await client.execute_command("PTTL", key) == -2:
                        break
                    await asyncio.sleep(0.05)
                assert await client.execute_command("PTTL", key) == -2
                recovered = await http.post(
                    ROUTE, content=json.dumps(_radius_body()), headers=_headers(actor)
                )
                assert recovered.status_code == 200
                assert await client.execute_command("GET", key) == "1"
                assert ports.session_creations == 6

            # Unreachable Redis fails closed (503) with zero DB sessions and no leaks.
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
                        for body in (
                            {"keyword": SECRET_KEYWORD},
                            _radius_body() | {"keyword": SECRET_KEYWORD},
                        ):
                            outage = await dead_http.post(
                                ROUTE,
                                content=json.dumps(body),
                                headers=_headers(actor),
                            )
                            assert outage.status_code == 503
                            assert outage.json()["error"]["code"] == "UNAVAILABLE"
                            for secret in (
                                SECRET_KEYWORD,
                                "55.751830",
                                "37.615720",
                                "127.0.0.1",
                                str(dead_port),
                                GW_TOKEN,
                            ):
                                assert secret not in outage.text
                                assert secret not in outage_logs.getvalue()
                        assert outage_ports.session_creations == 0

            # Live Redis resumes cleanly after outage.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                resumed = await http.post(ROUTE, content=b"{}", headers=_headers(actor))
                assert resumed.status_code == 200

    asyncio.run(exercise())


def test_http_post_quota_denials_consume_one_unit_and_skip_listing_query(
    settings: RedisSettings,
) -> None:
    actor = _fresh_actor()
    valid_user = _user_for(actor)

    async def exercise() -> None:
        async with _redis_window(settings, actor) as client:
            ports = _InstrumentedLazyPorts({actor.telegram_user_id.value: valid_user})
            app = _build_app(client, ports, io.StringIO())
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                # Pre-quota rejections leave Redis untouched and open zero DB sessions.
                for bad_body, expected_status in (
                    ({"limit": 0}, 400),
                    ({"unknown": 1}, 422),
                    (
                        {"claimed_telegram_user_id": actor.telegram_user_id.value + 1},
                        403,
                    ),
                ):
                    pre = await http.post(
                        ROUTE, content=json.dumps(bad_body), headers=_headers(actor)
                    )
                    assert pre.status_code == expected_status
                assert await client.execute_command("PTTL", _plain_key(actor)) == -2
                assert ports.session_creations == 0

                # 1. 404 UNREGISTERED consumes +1 quota, skips listing query.
                ports.users[actor.telegram_user_id.value] = None
                ports.calls.clear()
                r1 = await http.post(ROUTE, content=b"{}", headers=_headers(actor))
                assert r1.status_code == 404
                assert r1.json()["error"]["code"] == "UNREGISTERED"
                assert await client.execute_command("GET", _plain_key(actor)) == "1"
                assert ports.calls == ["identity"]

                # 2. 403 LEGAL_RECORDS_REQUIRED consumes +1 quota, skips listing query.
                ports.users[actor.telegram_user_id.value] = replace(
                    valid_user, terms_acceptance=None
                )
                ports.calls.clear()
                r2 = await http.post(ROUTE, content=b"{}", headers=_headers(actor))
                assert r2.status_code == 403
                assert r2.json()["error"]["code"] == "LEGAL_RECORDS_REQUIRED"
                assert await client.execute_command("GET", _plain_key(actor)) == "2"
                assert ports.calls == ["identity"]

                # 3. 403 FORBIDDEN consumes +1 quota, skips listing query.
                ports.users[actor.telegram_user_id.value] = valid_user
                ports.allowed = cast(bool, False)
                ports.calls.clear()
                r3 = await http.post(ROUTE, content=b"{}", headers=_headers(actor))
                assert r3.status_code == 403
                assert r3.json()["error"]["code"] == "FORBIDDEN"
                assert await client.execute_command("GET", _plain_key(actor)) == "3"
                assert ports.calls == ["identity", "access"]

                # 4. 400 UnknownCityError consumes +1 quota, skips listing query.
                ports.allowed = True
                ports.city = None
                ports.calls.clear()
                r4 = await http.post(
                    ROUTE,
                    content=json.dumps({"city_id": str(CITY_UUID)}),
                    headers=_headers(actor),
                )
                assert r4.status_code == 400
                assert r4.json()["error"]["code"] == "VALIDATION_ERROR"
                assert await client.execute_command("GET", _plain_key(actor)) == "4"
                assert ports.calls == ["identity", "access", "city"]

                # 5. 400 InactiveCityError consumes +1 quota, skips listing query.
                ports.city = replace(CITY, status=CityStatus.RETIRED)
                ports.calls.clear()
                r5 = await http.post(
                    ROUTE,
                    content=json.dumps({"city_id": str(CITY_UUID)}),
                    headers=_headers(actor),
                )
                assert r5.status_code == 400
                assert r5.json()["error"]["code"] == "VALIDATION_ERROR"
                assert await client.execute_command("GET", _plain_key(actor)) == "5"
                assert ports.calls == ["identity", "access", "city"]

    asyncio.run(exercise())
