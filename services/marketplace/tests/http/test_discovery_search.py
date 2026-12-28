"""Infrastructure-free HTTP contract and privacy tests for discovery search."""

import asyncio
import importlib
import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import Any, cast
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request
from starlette.types import Message

from marketplace.discovery.application.catalog import CityCatalogService
from marketplace.discovery.application.search import (
    PublicSearch,
    SearchUnavailableError,
)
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
from marketplace.discovery.infrastructure.search_rows import PostgresListingSearch
from marketplace.discovery.infrastructure.search_runner import (
    PostgresPublicSearchRunner,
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
from marketplace.identity.infrastructure.repository import PostgresIdentityRepository
from marketplace.listings.domain.eligibility import (
    ListingAvailabilityState,
    ListingStatus,
)
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.values import ListingCategory, ListingId

ROUTE = "/api/v1/discovery/search"
GW_TOKEN = "secret-gw-token-src09c-9981"
NTF_TOKEN = "secret-ntf-token-src09c-9982"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
VERSIONS = RequiredLegalVersions("terms-v1", "privacy-v1")
ACTOR_ID = 123456
ACTOR = TrustedTelegramIdentity(TelegramUserId(ACTOR_ID), "search_actor")
USER_ID = UserId(UUID("00000000-0000-4000-8000-000000000011"))
OWNER_ID = UserId(UUID("00000000-0000-4000-8000-000000000022"))
CITY_UUID = UUID("00000000-0000-4000-8000-0000000000ab")
LISTING_UUID = UUID("00000000-0000-4000-8000-000000000044")
PRIVATE_CENTER_LAT = "55.712349"
PRIVATE_CENTER_LON = "37.654321"
PRIVATE_LISTING_LAT = Decimal("55.712345")
PRIVATE_LISTING_LON = Decimal("37.654329")
SECRET_KEYWORD = "секретный_маркер_991"
SECRET_DESC = "private_desc_sentinel_772 секретный_маркер_991"
SECRET_PHONE = "+79995551122"
SECRET_EMAIL = "private.sentinel@example.org"
CITY = CityCatalogEntry(CityId(CITY_UUID), "RU", "Киров", "Кировская область")
USER = RegisteredUser(
    user_id=USER_ID,
    telegram_identity=ACTOR,
    display_name="Search User",
    terms_acceptance=TermsOfServiceAcceptance("terms-v1", NOW),
    privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("privacy-v1", NOW),
)
STATE = ListingAvailabilityState(
    ListingId(LISTING_UUID), ListingStatus.APPROVED, 1, 1, True
)
ROW = SearchCandidate(
    STATE,
    "Фотоаппарат Sony",
    SECRET_DESC,
    RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
    ListingLocation(CITY.city_id, GeoPoint(PRIVATE_LISTING_LAT, PRIVATE_LISTING_LON)),
)
STORE = run_path(str(Path(__file__).parents[1] / "identity" / "fake_rate_limits.py"))[
    "InMemoryRateLimitStore"
]


class _LazySearchDouble:
    """Fake ports modeling lazy session creation after quota enforcement."""

    def __init__(self) -> None:
        self.user: RegisteredUser | None = USER
        self.allowed: object = True
        self.city: CityCatalogEntry | None = CITY
        self.duplicate_city_name = True
        self.rows: tuple[SearchCandidate, ...] = (ROW,)
        self.calls: list[str] = []
        self.session_creations = 0
        self._session_open = False
        self.failure: str | None = None

    def begin_request(self) -> None:
        self._session_open = False

    def _ensure_session(self) -> None:
        if not self._session_open:
            self._session_open = True
            self.session_creations += 1

    async def get_by_telegram_user_id(
        self, actor_id: TelegramUserId
    ) -> RegisteredUser | None:
        self._ensure_session()
        self.calls.append("identity")
        if self.failure == "identity":
            raise RuntimeError(
                f"db leak {PRIVATE_CENTER_LAT} {SECRET_KEYWORD} {SECRET_PHONE}"
            )
        return self.user

    async def may_search(self, user_id: UserId) -> bool:
        self.calls.append("access")
        if self.failure == "access":
            raise RuntimeError(f"access leak {SECRET_EMAIL}")
        return cast(bool, self.allowed)

    async def get_by_id(self, city_id: CityId) -> CityCatalogEntry | None:
        self._ensure_session()
        self.calls.append("city")
        if self.failure == "city":
            raise RuntimeError(f"city leak {CITY_UUID}")
        return self.city

    async def list_active(
        self, *, country_code: str | None = None, query: str | None = None
    ) -> tuple[CityCatalogEntry, ...]:
        raise AssertionError("list_active must not be called")

    async def fetch(self, request: SearchRequest) -> tuple[SearchRow, ...]:
        self._ensure_session()
        self.calls.append("query")
        if self.failure == "query":
            raise RuntimeError(
                f"sql leak {PRIVATE_LISTING_LAT} {PRIVATE_CENTER_LON} {SECRET_DESC}"
            )
        if request.criteria.city_id is not None and self.city is not None:
            CityFilter.from_active_city(self.city)
        items: list[SearchRow] = []
        for idx, candidate in enumerate(self.rows):
            radius = request.criteria.radius
            point = candidate.location.coordinates
            distance = (
                radius.search_center.distance_m_to(point) if radius and point else None
            )
            row_city = (
                replace(self.city, city_id=candidate.location.city_id)
                if self.city is not None
                else replace(CITY, city_id=candidate.location.city_id)
            )
            items.append(
                SearchRow(
                    candidate,
                    ListingCategory.PHOTO_VIDEO,
                    NOW + timedelta(seconds=idx),
                    row_city,
                    self.duplicate_city_name,
                    2,
                    distance,
                )
            )
        return request.fetch_matches(items)


class _RequestRunner:
    def __init__(self, search: PublicSearch, double: _LazySearchDouble) -> None:
        self._search = search
        self._double = double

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
        self._double.begin_request()
        return await self._search.execute(
            actor=actor,
            criteria=criteria,
            sort=sort,
            limit=limit,
            offset=offset,
            claimed_telegram_user_id=claimed_telegram_user_id,
        )


class _Harness:
    def __init__(self) -> None:
        self.now = NOW
        self.store = STORE(lambda: self.now)
        self.double = _LazySearchDouble()
        self.logs = io.StringIO()
        configure_http_logging(stream=self.logs)
        self.search = PublicSearch(
            identities=self.double,
            access=self.double,
            listings=self.double,
            catalog=CityCatalogService(self.double),
            limits=PreventiveRateLimitService(self.store),
            required_versions=VERSIONS,
        )
        self.runner = _RequestRunner(self.search, self.double)
        settings = MarketplaceHttpSettings(
            gateway_service_token=GW_TOKEN,
            required_legal_versions=VERSIONS,
            notification_service_token=NTF_TOKEN,
        )

        def unused_uow() -> IdentityUnitOfWork:
            raise AssertionError("identity UoW should not be called by search")

        async def ready() -> None:
            return None

        self.app: FastAPI = create_app(
            settings=settings,
            identity_service=IdentityService(
                unused_uow,
                user_id_factory=lambda: USER_ID,
                clock=lambda: self.now,
            ),
            uow_factory=unused_uow,
            readiness_check=ready,
            public_search_service=self.runner,
        )

    def headers(
        self,
        *,
        token: str = GW_TOKEN,
        actor_id: str = str(ACTOR_ID),
        username: str | None = "search_actor",
        correlation_id: str | None = "trace-src09c-1",
    ) -> dict[str, str]:
        result: dict[str, str] = {
            "Authorization": f"Bearer {token}",
            "X-Actor-Telegram-User-Id": actor_id,
            "Content-Type": "application/json",
        }
        if username is not None:
            result["X-Actor-Telegram-Username"] = username
        if correlation_id is not None:
            result["X-Correlation-Id"] = correlation_id
        return result

    def post(
        self,
        body: dict[str, Any] | None = None,
        *,
        raw: bytes | None = None,
        headers: dict[str, str] | list[tuple[str, str]] | None = None,
        query: str = "",
    ) -> httpx.Response:
        async def send() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url="http://test",
            ) as client:
                req_headers = self.headers() if headers is None else headers
                url = f"{ROUTE}?{query}" if query else ROUTE
                if raw is not None:
                    return await client.post(url, content=raw, headers=req_headers)
                payload = json.dumps({} if body is None else body).encode("utf-8")
                return await client.post(url, content=payload, headers=req_headers)

        return asyncio.run(send())


def _radius_payload(**overrides: object) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "keyword": SECRET_KEYWORD,
        "city_id": str(CITY_UUID),
        "radius": {
            "latitude": PRIVATE_CENTER_LAT,
            "longitude": PRIVATE_CENTER_LON,
            "radius_km": 5,
        },
        "price": {
            "currency": "RUB",
            "period_unit": "DAY",
            "min_amount": "0.00",
            "max_amount": "0.00",
        },
        "sort": "DISTANCE_ASC",
        "limit": 5,
        "offset": 0,
    }
    return payload | overrides


def test_service_auth_scope_and_pre_routing_unmatched_logging() -> None:
    case = _Harness()
    missing_auth = case.post(
        {},
        headers={
            "X-Actor-Telegram-User-Id": str(ACTOR_ID),
            "Content-Type": "application/json",
        },
    )
    assert missing_auth.status_code == 401
    assert missing_auth.headers.get("WWW-Authenticate") == "Bearer"
    assert missing_auth.json()["error"]["code"] == "UNAUTHORIZED_SERVICE"

    wrong_token = case.post({}, headers=case.headers(token="wrong-token"))
    assert wrong_token.status_code == 401
    assert wrong_token.json()["error"]["code"] == "UNAUTHORIZED_SERVICE"

    ntf_scope = case.post(
        {},
        headers={
            "Authorization": f"Bearer {NTF_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    assert ntf_scope.status_code == 403
    assert ntf_scope.json()["error"]["code"] == "FORBIDDEN"
    assert not case.store.calls and case.double.session_creations == 0

    log_text = case.logs.getvalue()
    assert "route=unmatched status_code=401 caller=anonymous" in log_text
    assert "route=unmatched status_code=403 caller=notification_service" in log_text

    ok = case.post({}, headers=case.headers(correlation_id="bad id with spaces!"))
    assert ok.status_code == 200
    generated_trace = ok.headers["X-Correlation-Id"]
    assert UUID(generated_trace)
    final_logs = case.logs.getvalue()
    assert f"route={ROUTE} status_code=200 caller=telegram_gateway" in final_logs


@pytest.mark.parametrize("offset", [0, 5])
def test_distinguishes_unregistered_legal_records_forbidden_and_actor_mismatch(
    offset: int,
) -> None:
    case = _Harness()
    mismatch = case.post({"offset": offset, "claimed_telegram_user_id": ACTOR_ID + 1})
    assert mismatch.status_code == 403
    assert mismatch.json()["error"]["code"] == "ACTOR_MISMATCH"
    assert not case.store.calls and case.double.session_creations == 0

    case.double.user = None
    unreg = case.post({"offset": offset})
    assert unreg.status_code == 404
    assert unreg.json()["error"]["code"] == "UNREGISTERED"
    assert len(case.store.calls) == 1
    assert case.double.session_creations == 1
    assert case.double.calls == ["identity"]

    for bad_user in (
        replace(USER, terms_acceptance=None),
        replace(USER, privacy_notice_acknowledgment=None),
        replace(USER, terms_acceptance=TermsOfServiceAcceptance("old", NOW)),
        replace(
            USER,
            privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("old", NOW),
        ),
    ):
        case.double.calls.clear()
        case.double.user = bad_user
        prior_quota = len(case.store.calls)
        legal = case.post({"offset": offset})
        assert legal.status_code == 403
        assert legal.json()["error"]["code"] == "LEGAL_RECORDS_REQUIRED"
        assert len(case.store.calls) == prior_quota + 1
        assert case.double.calls == ["identity"]

    case.double.user = USER
    for denied in (False, None, 1):
        case.double.calls.clear()
        case.double.allowed = denied
        prior_quota = len(case.store.calls)
        forbidden = case.post({"offset": offset})
        assert forbidden.status_code == 403
        assert forbidden.json()["error"]["code"] == "FORBIDDEN"
        assert len(case.store.calls) == prior_quota + 1
        assert case.double.calls == ["identity", "access"]

    # Eligible registered actor without optional contacts or disclosure consent.
    case.double.allowed = True
    case.double.calls.clear()
    ok = case.post({"offset": offset})
    assert ok.status_code == 200
    assert case.double.calls == ["identity", "access", "query"]


@pytest.mark.parametrize(
    ("raw", "headers", "query"),
    [
        (b"{}", None, "limit=5"),
        (b"{}", None, f"latitude={PRIVATE_CENTER_LAT}"),
        (
            b"{}",
            [
                ("Authorization", f"Bearer {GW_TOKEN}"),
                ("X-Actor-Telegram-User-Id", str(ACTOR_ID)),
                ("Content-Type", "text/plain"),
            ],
            "",
        ),
        (
            b"{}",
            [
                ("Authorization", f"Bearer {GW_TOKEN}"),
                ("X-Actor-Telegram-User-Id", str(ACTOR_ID)),
                ("Content-Type", "application/json"),
                ("Content-Type", "application/json"),
            ],
            "",
        ),
        (
            b"{}",
            [
                ("Authorization", f"Bearer {GW_TOKEN}"),
                ("X-Actor-Telegram-User-Id", "not-an-int"),
                ("Content-Type", "application/json"),
            ],
            "",
        ),
        (
            b"{}",
            [
                ("Authorization", f"Bearer {GW_TOKEN}"),
                ("X-Actor-Telegram-User-Id", str(ACTOR_ID)),
                ("Content-Type", "application/json"),
                ("Content-Length", "not-a-number"),
            ],
            "",
        ),
        (
            b"{}",
            [
                ("Authorization", f"Bearer {GW_TOKEN}"),
                ("X-Actor-Telegram-User-Id", str(ACTOR_ID)),
                ("Content-Type", "application/json"),
                ("Content-Length", "99999"),
            ],
            "",
        ),
        (b'{"keyword": "' + b"a" * 8200 + b'"}', None, ""),
        (b"", None, ""),
        (b"null", None, ""),
        (b"[]", None, ""),
        (b'"text"', None, ""),
        (b"{", None, ""),
        (b'{"limit": 5, "limit": 6}', None, ""),
        (b'{"limit": NaN}', None, ""),
        (b'{"limit": Infinity}', None, ""),
        (b'{"limit": -Infinity}', None, ""),
    ],
)
def test_strict_header_query_and_json_body_guards_return_400_before_quota_and_db(
    raw: bytes, headers: list[tuple[str, str]] | None, query: str
) -> None:
    case = _Harness()
    resp = case.post(raw=raw, headers=headers, query=query)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
    assert not case.store.calls and case.double.session_creations == 0


@pytest.mark.parametrize(
    "payload",
    [
        {"unknown": 1},
        {"keyword": 123},
        {"city_id": 123},
        {"sort": None},
        {"sort": "RELEVANCE"},
        {"limit": None},
        {"limit": True},
        {"limit": 5.0},
        {"limit": "5"},
        {"offset": None},
        {"offset": False},
        {"offset": "0"},
        {"claimed_telegram_user_id": True},
        {"claimed_telegram_user_id": "123"},
        {"radius": {}},
        {"radius": {"latitude": 55.75, "longitude": "37.6", "radius_km": 5}},
        {"radius": {"latitude": "55.75", "longitude": 37.6, "radius_km": 5}},
        {"radius": {"latitude": "55.75", "longitude": "37.6", "radius_km": True}},
        {"radius": {"latitude": "55.75", "longitude": "37.6"}},
        {
            "radius": {
                "latitude": "55.75",
                "longitude": "37.6",
                "radius_km": 5,
                "extra": 1,
            }
        },
        {"price": {}},
        {"price": {"currency": "RUB"}},
        {"price": {"period_unit": "DAY"}},
        {"price": {"currency": "BTC", "period_unit": "DAY"}},
        {"price": {"currency": "RUB", "period_unit": "YEAR"}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": 0}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "max_amount": 10.5}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": False}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "extra": "x"}},
    ],
)
def test_deterministic_422_schema_validation_precedes_quota_and_db(
    payload: dict[str, Any],
) -> None:
    case = _Harness()
    resp = case.post(payload)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
    assert not case.store.calls and case.double.session_creations == 0


@pytest.mark.parametrize(
    "payload",
    [
        {"keyword": ""},
        {"keyword": "   "},
        {"keyword": "a"},
        {"keyword": "line1\nline2"},
        {"keyword": "one two three four five six seven eight nine"},
        {"keyword": "x" * 257},
        {"city_id": "not-a-uuid"},
        {"city_id": str(CITY_UUID).upper()},
        {"city_id": CITY_UUID.hex},
        {"city_id": "{" + str(CITY_UUID) + "}"},
        {"radius": {"latitude": "", "longitude": "37.6", "radius_km": 5}},
        {"radius": {"latitude": " 55.75", "longitude": "37.6", "radius_km": 5}},
        {"radius": {"latitude": ".5", "longitude": "37.6", "radius_km": 5}},
        {"radius": {"latitude": "55.", "longitude": "37.6", "radius_km": 5}},
        {"radius": {"latitude": "1e1", "longitude": "37.6", "radius_km": 5}},
        {"radius": {"latitude": "1_0", "longitude": "37.6", "radius_km": 5}},
        {"radius": {"latitude": "NaN", "longitude": "37.6", "radius_km": 5}},
        {"radius": {"latitude": "55.1234567", "longitude": "37.6", "radius_km": 5}},
        {"radius": {"latitude": "90.000001", "longitude": "37.6", "radius_km": 5}},
        {"radius": {"latitude": "-90.000001", "longitude": "37.6", "radius_km": 5}},
        {"radius": {"latitude": "55.75", "longitude": "180.000001", "radius_km": 5}},
        {"radius": {"latitude": "55.75", "longitude": "-180.000001", "radius_km": 5}},
        {"radius": {"latitude": "٥٥.٠", "longitude": "37.6", "radius_km": 5}},
        {"radius": {"latitude": "55.75", "longitude": "37.6", "radius_km": 0}},
        {"radius": {"latitude": "55.75", "longitude": "37.6", "radius_km": 2}},
        {"radius": {"latitude": "55.75", "longitude": "37.6", "radius_km": 101}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": ""}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": " 10.00"}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": "+10.00"}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": "-1.00"}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": ".50"}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": "10."}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": "1e2"}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": "1_000"}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": "10.005"}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": "NaN"}},
        {"price": {"currency": "RUB", "period_unit": "DAY", "min_amount": "١٠.٠٠"}},
        {
            "price": {
                "currency": "RUB",
                "period_unit": "DAY",
                "max_amount": "10000000000000000.00",
            }
        },
        {
            "price": {
                "currency": "RUB",
                "period_unit": "DAY",
                "min_amount": "20.00",
                "max_amount": "10.00",
            }
        },
        {"sort": "PRICE_ASC"},
        {"sort": "PRICE_DESC"},
        {"sort": "DISTANCE_ASC"},
        {"limit": 0},
        {"limit": 21},
        {"offset": -1},
        {"offset": 1000},
    ],
)
def test_deterministic_400_lexical_and_domain_validation_precedes_quota_and_db(
    payload: dict[str, Any],
) -> None:
    case = _Harness()
    resp = case.post(payload)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
    assert not case.store.calls and case.double.session_creations == 0


@pytest.mark.parametrize(
    "city",
    [
        None,
        replace(CITY, status=CityStatus.RETIRED),
        replace(
            CITY,
            status=CityStatus.MERGED,
            merged_into_city_id=CityId(UUID("00000000-0000-4000-8000-000000000099")),
        ),
    ],
)
def test_unknown_and_inactive_city_consume_quota_and_return_400_before_listing_query(
    city: CityCatalogEntry | None,
) -> None:
    case = _Harness()
    case.double.city = city
    resp = case.post({"city_id": str(CITY_UUID)})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
    assert len(case.store.calls) == 1
    assert case.double.session_creations == 1
    assert case.double.calls == ["identity", "access", "city"]


def test_disjoint_rate_limits_and_redis_outage_never_open_db_session() -> None:
    case = _Harness()
    for _ in range(5):
        assert case.post(_radius_payload()).status_code == 200
    sessions_before = case.double.session_creations
    blocked_radius = case.post(_radius_payload(offset=5))
    assert blocked_radius.status_code == 429
    assert blocked_radius.json()["error"]["code"] == "RATE_LIMITED"
    assert blocked_radius.headers["Retry-After"] == "60"
    assert case.double.session_creations == sessions_before

    # Disjoint plain search quota remains available.
    for _ in range(30):
        assert case.post({}).status_code == 200
    sessions_before = case.double.session_creations
    blocked_plain = case.post({"offset": 5})
    assert blocked_plain.status_code == 429
    assert blocked_plain.json()["error"]["code"] == "RATE_LIMITED"
    assert blocked_plain.headers["Retry-After"] == "60"
    assert case.double.session_creations == sessions_before

    case.store.unavailable = True
    for payload in ({}, _radius_payload()):
        sessions_before = case.double.session_creations
        outage = case.post(payload)
        assert outage.status_code == 503
        assert outage.json()["error"]["code"] == "UNAVAILABLE"
        assert case.double.session_creations == sessions_before


def test_public_projection_pagination_zero_price_and_null_next_offset() -> None:
    case = _Harness()
    radius_ok = case.post(_radius_payload())
    assert radius_ok.status_code == 200
    body = radius_ok.json()
    assert body == {
        "items": [
            {
                "listing_id": str(LISTING_UUID),
                "title": "Фотоаппарат Sony",
                "category": "PHOTO_VIDEO",
                "price": {
                    "amount": "0.00",
                    "currency": "RUB",
                    "period_unit": "DAY",
                },
                "city_label": "Киров, Кировская область",
                "photo_count": 2,
                "created_at": "2026-01-01T12:00:00Z",
                "distance_bucket_km": 1,
            }
        ],
        "has_more": False,
        "next_offset": None,
        "navigation_limit_reached": False,
        "limit": 5,
        "offset": 0,
    }
    assert "next_offset" in body and body["next_offset"] is None

    # Unit-only price filter and plain search omit distance band (null) and
    # keep next_offset=null.
    plain_ok = case.post(
        {
            "price": {"currency": "RUB", "period_unit": "DAY"},
            "sort": "PRICE_ASC",
            "limit": 5,
            "offset": 0,
        }
    )
    assert plain_ok.status_code == 200
    plain_body = plain_ok.json()
    assert plain_body["items"][0]["distance_bucket_km"] is None
    assert plain_body["has_more"] is False
    assert plain_body["next_offset"] is None
    assert plain_body["navigation_limit_reached"] is False

    # Maximum representable price bound is accepted (not a business cap).
    max_ok = case.post(
        {
            "price": {
                "currency": "RUB",
                "period_unit": "DAY",
                "max_amount": "9999999999999999.99",
            }
        }
    )
    assert max_ok.status_code == 200

    # Window cap (offset=995, limit=5 with 1001 rows) sets next_offset=null
    # and navigation_limit_reached=true.
    case.double.rows = tuple(
        replace(
            ROW,
            availability=replace(STATE, listing_id=ListingId(UUID(int=i + 1))),
        )
        for i in range(1001)
    )
    for extra in ({}, {"radius": _radius_payload()["radius"]}):
        first = case.post({"limit": 5, "offset": 0} | extra)
        assert first.status_code == 200
        first_body = first.json()
        assert first_body["has_more"] is True
        assert first_body["next_offset"] == 5
        assert first_body["navigation_limit_reached"] is False

        cap = case.post({"limit": 5, "offset": 995} | extra)
        assert cap.status_code == 200
        cap_body = cap.json()
        assert len(cap_body["items"]) == 5
        assert cap_body["has_more"] is False
        assert cap_body["next_offset"] is None
        assert cap_body["navigation_limit_reached"] is True

    # Empty result is 200 OK, distinct from 503 UNAVAILABLE.
    case.double.rows = ()
    empty = case.post({})
    assert empty.status_code == 200
    assert empty.json() == {
        "items": [],
        "has_more": False,
        "next_offset": None,
        "navigation_limit_reached": False,
        "limit": 5,
        "offset": 0,
    }


def test_private_sentinels_and_distance_bands_excluded_from_outputs() -> None:
    case = _Harness()
    sentinels = (
        PRIVATE_CENTER_LAT,
        PRIVATE_CENTER_LON,
        str(PRIVATE_LISTING_LAT),
        str(PRIVATE_LISTING_LON),
        SECRET_KEYWORD,
        SECRET_DESC,
        SECRET_PHONE,
        SECRET_EMAIL,
        str(CITY_UUID),
        str(OWNER_ID.value),
        GW_TOKEN,
        NTF_TOKEN,
    )
    error_responses: list[httpx.Response] = []

    ok_radius = case.post(_radius_payload())
    assert ok_radius.status_code == 200
    ok_plain = case.post({})
    assert ok_plain.status_code == 200

    # Validation errors carrying private coordinates / keywords.
    error_responses.append(
        case.post(
            {
                "keyword": f"{SECRET_KEYWORD}\nline2",
                "radius": {
                    "latitude": f"{PRIVATE_CENTER_LAT}9",
                    "longitude": PRIVATE_CENTER_LON,
                    "radius_km": 5,
                },
            }
        )
    )
    error_responses.append(
        case.post(
            {
                "keyword": SECRET_KEYWORD,
                "radius": {
                    "latitude": 55.712349,
                    "longitude": PRIVATE_CENTER_LON,
                    "radius_km": 5,
                },
            }
        )
    )
    # Auth / scope denials.
    error_responses.append(
        case.post(_radius_payload(), headers=case.headers(token="bad-token"))
    )
    error_responses.append(
        case.post(_radius_payload(claimed_telegram_user_id=ACTOR_ID + 99))
    )
    case.double.user = replace(USER, terms_acceptance=None)
    error_responses.append(case.post(_radius_payload()))
    case.double.user = USER
    case.double.allowed = False
    error_responses.append(case.post(_radius_payload()))
    case.double.allowed = True
    case.double.user = None
    error_responses.append(case.post(_radius_payload()))
    case.double.user = USER

    # DB / query failure (503) and Redis outage (503) and 429.
    case.double.failure = "query"
    error_responses.append(case.post(_radius_payload()))
    case.double.failure = None
    # Trigger 429 on radius search (already consumed 5 radius calls above).
    error_responses.append(case.post(_radius_payload()))
    case.store.unavailable = True
    error_responses.append(case.post(_radius_payload()))

    assert [r.status_code for r in error_responses] == [
        400,
        422,
        401,
        403,
        403,
        403,
        404,
        503,
        429,
        503,
    ]
    for resp in (ok_radius, ok_plain, *error_responses):
        text_body = resp.text
        for secret in sentinels:
            assert secret not in text_body
    for err in error_responses:
        assert "distance_bucket_km" not in err.text
    logs = case.logs.getvalue()
    for secret in sentinels:
        assert secret not in logs
    assert "distance_bucket_km" not in logs
    assert "route=unmatched status_code=401" in logs
    assert f"route={ROUTE} status_code=503" in logs


def test_search_runner_module_exposes_runner_and_registered_access() -> None:
    mod = importlib.import_module("marketplace.discovery.infrastructure.search_runner")
    access = mod.CurrentRegisteredSearchAccess()
    assert asyncio.run(access.may_search(USER_ID)) is True
    assert asyncio.run(access.may_search(cast(UserId, "not-a-user-id"))) is False
    assert hasattr(mod, "PostgresPublicSearchRunner")


class _FakeErrorSession:
    def __init__(self, *, fail_on: str, secret: str) -> None:
        self._fail_on = fail_on
        self._secret = secret
        self._active = False

    def in_transaction(self) -> bool:
        return self._active

    async def begin(self) -> None:
        self._active = True

    async def execute(self, _stmt: object) -> None:
        if self._fail_on == "init":
            raise RuntimeError(f"db init leak {self._secret}")

    async def rollback(self) -> None:
        self._active = False
        if self._fail_on == "rollback":
            raise RuntimeError(f"db rollback leak {self._secret}")

    async def close(self) -> None:
        if self._fail_on == "close":
            raise RuntimeError(f"db close leak {self._secret}")


@pytest.mark.parametrize("fail_on", ["init", "rollback", "close"])
def test_search_runner_strips_private_exception_cause_and_context(
    fail_on: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = f"{PRIVATE_CENTER_LAT} {PRIVATE_CENTER_LON} {SECRET_KEYWORD}"

    def fake_sessions(*, autobegin: bool = True) -> AsyncSession:
        assert autobegin is False
        return cast(AsyncSession, _FakeErrorSession(fail_on=fail_on, secret=secret))

    async def fake_user(
        _self: PostgresIdentityRepository, _actor_id: TelegramUserId
    ) -> RegisteredUser:
        return USER

    async def fake_fetch(
        _self: PostgresListingSearch, _request: SearchRequest
    ) -> tuple[SearchRow, ...]:
        return ()

    monkeypatch.setattr(
        PostgresIdentityRepository, "get_by_telegram_user_id", fake_user
    )
    monkeypatch.setattr(PostgresListingSearch, "fetch", fake_fetch)

    runner = PostgresPublicSearchRunner(
        cast(async_sessionmaker[AsyncSession], fake_sessions),
        limits=PreventiveRateLimitService(STORE(lambda: NOW)),
        required_versions=VERSIONS,
    )
    with pytest.raises(SearchUnavailableError, match="Search unavailable") as caught:
        asyncio.run(runner.execute(actor=ACTOR, criteria=SearchCriteria()))
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    for sentinel in (PRIVATE_CENTER_LAT, PRIVATE_CENTER_LON, SECRET_KEYWORD):
        assert sentinel not in str(caught.value)
        assert sentinel not in repr(caught.value)


def test_http_endpoint_validation_error_strips_private_input_and_context() -> None:
    case = _Harness()
    matches = [
        r
        for r in case.app.routes
        if isinstance(r, APIRoute) and r.path == ROUTE and "POST" in (r.methods or ())
    ]
    assert len(matches) == 1
    endpoint = matches[0].endpoint

    raw_body = json.dumps(
        {
            "keyword": SECRET_KEYWORD,
            "radius": {
                "latitude": 55.712349,
                "longitude": PRIVATE_CENTER_LON,
                "radius_km": 5,
            },
        }
    ).encode("utf-8")
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": raw_body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": ROUTE,
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-actor-telegram-user-id", str(ACTOR_ID).encode("ascii")),
        ],
    }
    req = Request(scope, receive)
    req.state.caller = "telegram_gateway"

    with pytest.raises(RequestValidationError) as caught:
        asyncio.run(endpoint(req))
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    errors = caught.value.errors()
    assert errors
    for err in errors:
        assert "input" not in err
    for sentinel in (
        SECRET_KEYWORD,
        PRIVATE_CENTER_LAT,
        PRIVATE_CENTER_LON,
        "55.712349",
    ):
        assert sentinel not in repr(errors)
        assert sentinel not in str(caught.value)
        assert sentinel not in repr(caught.value)


def test_http_endpoint_validation_error_strips_unknown_key_sentinels() -> None:
    case = _Harness()
    matches = [
        r
        for r in case.app.routes
        if isinstance(r, APIRoute) and r.path == ROUTE and "POST" in (r.methods or ())
    ]
    assert len(matches) == 1
    endpoint = matches[0].endpoint

    unknown_key = f"extra_{SECRET_KEYWORD}_{PRIVATE_CENTER_LAT}"
    raw_body = json.dumps({unknown_key: "x"}).encode("utf-8")
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": raw_body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": ROUTE,
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-actor-telegram-user-id", str(ACTOR_ID).encode("ascii")),
        ],
    }
    req = Request(scope, receive)
    req.state.caller = "telegram_gateway"

    with pytest.raises(RequestValidationError) as caught:
        asyncio.run(endpoint(req))
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    errors = caught.value.errors()
    assert errors
    for sentinel in (unknown_key, SECRET_KEYWORD, PRIVATE_CENTER_LAT):
        assert sentinel not in repr(errors)
        assert sentinel not in str(caught.value)
        assert sentinel not in repr(caught.value)
