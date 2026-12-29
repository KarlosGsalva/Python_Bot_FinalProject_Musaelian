"""Infrastructure-free HTTP contract and privacy tests for public listing details."""

import asyncio
import io
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from typing import cast
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import Message, Scope

from marketplace.discovery.application.detail import (
    DetailSnapshot,
    ListingDetail,
    PublicListingDetail,
)
from marketplace.discovery.domain.location import (
    CityCatalogEntry,
    CityId,
    GeoPoint,
    ListingLocation,
)
from marketplace.discovery.infrastructure.detail_runner import (
    PostgresPublicDetailRunner,
)
from marketplace.http import app as http_app
from marketplace.http.app import create_app
from marketplace.http.discovery import PublicDetailExecutor, PublicSearchExecutor
from marketplace.http.discovery_schemas import DiscoveryDetailResponse, parse_listing_id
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
from marketplace.listings.domain.draft import ListingDraft
from marketplace.listings.domain.eligibility import ListingStatus
from marketplace.listings.domain.money import Currency, RentalPeriodUnit, RentalPrice
from marketplace.listings.domain.submission import ModerationListing
from marketplace.listings.domain.values import (
    ListingCategory,
    ListingContactMode,
    ListingContactPreferences,
    ListingId,
    ListingValidationError,
    SubmissionId,
)

ROUTE_PREFIX = "/api/v1/discovery/listings"
ROUTE_PATTERN = "/api/v1/discovery/listings/{listing_id}"
SEARCH_ROUTE = "/api/v1/discovery/search"
GW_TOKEN = "secret-gw-token-src09d-9981"
NTF_TOKEN = "secret-ntf-token-src09d-9982"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
VERSIONS = RequiredLegalVersions("terms-v1", "privacy-v1")
ACTOR_ID = 123456
ACTOR = TrustedTelegramIdentity(TelegramUserId(ACTOR_ID), "detail_actor")
USER_ID = UserId(UUID("00000000-0000-4000-8000-000000000011"))
OWNER_ID = UserId(UUID("00000000-0000-4000-8000-000000000022"))
CITY_UUID = UUID("00000000-0000-4000-8000-0000000000ab")
LISTING_UUID = UUID("550e8400-e29b-41d4-a716-446655440000")
TARGET = ListingId(LISTING_UUID)
PRIVATE_LAT = Decimal("55.712345")
PRIVATE_LON = Decimal("37.654329")
SECRET_FILE_ID = "AgACAgIAAxkBAA-private-file-id-771"
SECRET_PHONE = "+79995551122"
SECRET_EMAIL = "private.detail@example.org"
CITY = CityCatalogEntry(CityId(CITY_UUID), "RU", "Киров", "Кировская область")
USER = RegisteredUser(
    user_id=USER_ID,
    telegram_identity=ACTOR,
    display_name="Detail User",
    terms_acceptance=TermsOfServiceAcceptance("terms-v1", NOW),
    privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("privacy-v1", NOW),
)
DRAFT = ListingDraft(
    listing_id=TARGET,
    owner_user_id=OWNER_ID,
    title="Фотоаппарат Sony",
    description="Комплект с объективом",
    rental_terms="Возврат с аккумулятором",
    category=ListingCategory.PHOTO_VIDEO,
    price=RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
    location=ListingLocation(CITY.city_id, GeoPoint(PRIVATE_LAT, PRIVATE_LON)),
    contact_preferences=ListingContactPreferences(
        ListingContactMode.IN_BOT_AND_DIRECT, share_phone=True, share_email=True
    ),
    photos=(SECRET_FILE_ID, f"{SECRET_FILE_ID}-2"),
    created_at=NOW,
    updated_at=NOW + timedelta(hours=1),
)
LISTING = ModerationListing(DRAFT, ListingStatus.APPROVED, 2, 2, is_active=True)
CURRENT = DetailSnapshot(LISTING, CITY, duplicate_city_name=True)
STORE = run_path(str(Path(__file__).parents[1] / "identity" / "fake_rate_limits.py"))[
    "InMemoryRateLimitStore"
]


def _snapshot_for(listing_id: ListingId) -> DetailSnapshot:
    draft = replace(DRAFT, listing_id=listing_id)
    listing = replace(LISTING, draft=draft)
    return DetailSnapshot(listing, CITY, duplicate_city_name=True)


class _LazyDetailDouble:
    """Fake ports modeling lazy session creation after quota enforcement."""

    def __init__(self) -> None:
        self.user: RegisteredUser | None = USER
        self.allowed: object = True
        self.snapshot: DetailSnapshot | None = CURRENT
        self.dynamic_snapshot = False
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
            raise RuntimeError(f"identity leak {SECRET_PHONE} {SECRET_EMAIL}")
        return self.user

    async def may_view_detail(self, user_id: UserId, listing_id: ListingId) -> bool:
        self.calls.append("access")
        if self.failure == "access":
            raise RuntimeError(f"access leak {OWNER_ID.value}")
        return cast(bool, self.allowed)

    async def fetch(self, listing_id: ListingId) -> DetailSnapshot | None:
        self._ensure_session()
        self.calls.append("query")
        if self.failure == "query":
            raise RuntimeError(
                f"sql leak {PRIVATE_LAT} {PRIVATE_LON} {SECRET_FILE_ID} {CITY_UUID}"
            )
        if self.dynamic_snapshot:
            return _snapshot_for(listing_id)
        return self.snapshot


class _DetailRunner:
    def __init__(self, service: PublicListingDetail, double: _LazyDetailDouble) -> None:
        self._service = service
        self._double = double
        self.boom = False

    async def execute(
        self,
        *,
        actor: TrustedTelegramIdentity,
        listing_id: ListingId,
        claimed_telegram_user_id: int | None = None,
    ) -> ListingDetail | None:
        if self.boom:
            raise RuntimeError(f"unexpected boom {SECRET_PHONE} {SECRET_FILE_ID}")
        self._double.begin_request()
        return await self._service.execute(
            actor=actor,
            listing_id=listing_id,
            claimed_telegram_user_id=claimed_telegram_user_id,
        )


def _unused_uow() -> IdentityUnitOfWork:
    raise AssertionError("identity UoW should not be called by discovery detail")


async def _ready() -> None:
    return None


def _settings() -> MarketplaceHttpSettings:
    return MarketplaceHttpSettings(
        gateway_service_token=GW_TOKEN,
        required_legal_versions=VERSIONS,
        notification_service_token=NTF_TOKEN,
    )


class _Harness:
    def __init__(self) -> None:
        self.now = NOW
        self.store = STORE(lambda: self.now)
        self.double = _LazyDetailDouble()
        self.logs = io.StringIO()
        configure_http_logging(stream=self.logs)
        self.service = PublicListingDetail(
            identities=self.double,
            access=self.double,
            listings=self.double,
            limits=PreventiveRateLimitService(self.store),
            required_versions=VERSIONS,
        )
        self.runner = _DetailRunner(self.service, self.double)
        self.app: FastAPI = create_app(
            settings=_settings(),
            identity_service=IdentityService(
                _unused_uow,
                user_id_factory=lambda: USER_ID,
                clock=lambda: self.now,
            ),
            uow_factory=_unused_uow,
            readiness_check=_ready,
            public_detail_service=self.runner,
        )

    def headers(
        self,
        *,
        token: str = GW_TOKEN,
        actor_id: str = str(ACTOR_ID),
        username: str | None = "detail_actor",
        correlation_id: str | None = "trace-src09d-1",
    ) -> dict[str, str]:
        result: dict[str, str] = {
            "Authorization": f"Bearer {token}",
            "X-Actor-Telegram-User-Id": actor_id,
        }
        if username is not None:
            result["X-Actor-Telegram-Username"] = username
        if correlation_id is not None:
            result["X-Correlation-Id"] = correlation_id
        return result

    def request(
        self,
        method: str = "GET",
        listing_id: str = str(LISTING_UUID),
        *,
        headers: dict[str, str] | list[tuple[str, str]] | None = None,
        query: str = "",
        content: bytes | AsyncIterator[bytes] | None = None,
        path: str | None = None,
    ) -> httpx.Response:
        async def send() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url="http://test",
            ) as client:
                req_headers = self.headers() if headers is None else headers
                base_path = f"{ROUTE_PREFIX}/{listing_id}" if path is None else path
                url = f"{base_path}?{query}" if query else base_path
                return await client.request(
                    method, url, headers=req_headers, content=content
                )

        return asyncio.run(send())


def test_auth_scope_middleware_no_store_and_unrelated_routes_unchanged() -> None:
    case = _Harness()
    missing_auth = case.request(headers={"X-Actor-Telegram-User-Id": str(ACTOR_ID)})
    assert missing_auth.status_code == 401
    assert missing_auth.headers.get("WWW-Authenticate") == "Bearer"
    assert missing_auth.headers.get("Cache-Control") == "no-store"
    assert missing_auth.json()["error"]["code"] == "UNAUTHORIZED_SERVICE"

    wrong_token = case.request(headers=case.headers(token="wrong-token"))
    assert wrong_token.status_code == 401
    assert wrong_token.headers.get("Cache-Control") == "no-store"
    assert wrong_token.json()["error"]["code"] == "UNAUTHORIZED_SERVICE"

    ntf_scope = case.request(headers={"Authorization": f"Bearer {NTF_TOKEN}"})
    assert ntf_scope.status_code == 403
    assert ntf_scope.headers.get("Cache-Control") == "no-store"
    assert ntf_scope.json()["error"]["code"] == "FORBIDDEN"
    assert not case.store.calls and case.double.session_creations == 0

    wrong_method = case.request(method="POST")
    assert wrong_method.status_code == 405
    assert "GET" in wrong_method.headers.get("Allow", "")
    assert wrong_method.headers.get("Cache-Control") == "no-store"

    # Unrelated routes (both public probe and /api/v1/ auth failure) stay unchanged.
    health = case.request(path="/healthz", headers={})
    assert health.status_code == 200
    assert "cache-control" not in {k.lower() for k in health.headers}
    other_api = case.request(
        method="POST", path=SEARCH_ROUTE, headers={"Authorization": "Bearer wrong"}
    )
    assert other_api.status_code == 401
    assert "cache-control" not in {k.lower() for k in other_api.headers}

    log_text = case.logs.getvalue()
    assert "route=unmatched status_code=401 caller=anonymous" in log_text
    assert "route=unmatched status_code=403 caller=notification_service" in log_text


@pytest.mark.parametrize(
    "raw_uuid",
    [
        "00000000-0000-0000-0000-000000000000",
        "6ba7b810-9dad-11d1-80b4-00c04fd430c8",
        "550e8400-e29b-41d4-a716-446655440000",
        "019572a1-7c2b-7d4a-9b10-3e4f5a6b7c8d",
    ],
)
def test_accepts_canonical_lowercase_hyphenated_uuids_across_versions(
    raw_uuid: str,
) -> None:
    case = _Harness()
    case.double.dynamic_snapshot = True
    resp = case.request(listing_id=raw_uuid)
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"
    assert resp.json()["listing_id"] == raw_uuid
    assert len(case.store.calls) == 1


@pytest.mark.parametrize(
    "bad_uuid",
    [
        str(LISTING_UUID).upper(),
        "550e8400-E29b-41d4-a716-446655440000",
        LISTING_UUID.hex,
        "{" + str(LISTING_UUID) + "}",
        f"urn:uuid:{LISTING_UUID}",
        f"%20{LISTING_UUID}",
        f"{LISTING_UUID}%20",
        "not-a-uuid",
    ],
)
def test_non_canonical_uuid_rejected_before_quota_and_db(bad_uuid: str) -> None:
    case = _Harness()
    resp = case.request(listing_id=bad_uuid)
    assert resp.status_code == 400
    assert resp.headers.get("Cache-Control") == "no-store"
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
    assert not case.store.calls and case.double.session_creations == 0


@pytest.mark.parametrize(
    ("headers", "query", "content"),
    [
        ([("Authorization", f"Bearer {GW_TOKEN}")], "", None),
        (
            [
                ("Authorization", f"Bearer {GW_TOKEN}"),
                ("X-Actor-Telegram-User-Id", str(ACTOR_ID)),
                ("X-Actor-Telegram-User-Id", str(ACTOR_ID)),
            ],
            "",
            None,
        ),
        (
            [
                ("Authorization", f"Bearer {GW_TOKEN}"),
                ("X-Actor-Telegram-User-Id", "not-an-int"),
            ],
            "",
            None,
        ),
        (
            [
                ("Authorization", f"Bearer {GW_TOKEN}"),
                ("X-Actor-Telegram-User-Id", str(ACTOR_ID)),
                ("X-Actor-Telegram-Username", "one"),
                ("X-Actor-Telegram-Username", "two"),
            ],
            "",
            None,
        ),
        (
            [
                ("Authorization", f"Bearer {GW_TOKEN}"),
                ("X-Actor-Telegram-User-Id", str(ACTOR_ID)),
                ("X-Actor-Telegram-Username", "bad user!"),
            ],
            "",
            None,
        ),
        (None, "foo=bar", None),
        (None, "=1", None),
        (None, "", b"{}"),
        (
            [
                ("Authorization", f"Bearer {GW_TOKEN}"),
                ("X-Actor-Telegram-User-Id", str(ACTOR_ID)),
                ("Content-Length", "not-a-number"),
            ],
            "",
            None,
        ),
        (
            [
                ("Authorization", f"Bearer {GW_TOKEN}"),
                ("X-Actor-Telegram-User-Id", str(ACTOR_ID)),
                ("Content-Length", "0"),
                ("Content-Length", "0"),
            ],
            "",
            None,
        ),
    ],
)
def test_invalid_headers_query_and_nonempty_body_rejected_before_quota(
    headers: list[tuple[str, str]] | None,
    query: str,
    content: bytes | None,
) -> None:
    case = _Harness()
    resp = case.request(headers=headers, query=query, content=content)
    assert resp.status_code == 400
    assert resp.headers.get("Cache-Control") == "no-store"
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
    assert not case.store.calls and case.double.session_creations == 0


def test_chunked_nonempty_body_rejected_before_quota_and_zero_length_allowed() -> None:
    case = _Harness()

    async def chunks() -> AsyncIterator[bytes]:
        yield b"x"

    chunked = case.request(content=chunks())
    assert chunked.status_code == 400
    assert chunked.headers.get("Cache-Control") == "no-store"
    assert chunked.json()["error"]["code"] == "VALIDATION_ERROR"
    assert not case.store.calls and case.double.session_creations == 0

    zero_len = case.request(
        headers=[
            ("Authorization", f"Bearer {GW_TOKEN}"),
            ("X-Actor-Telegram-User-Id", str(ACTOR_ID)),
            ("Content-Length", "0"),
        ],
        content=b"",
    )
    assert zero_len.status_code == 200
    assert zero_len.headers.get("Cache-Control") == "no-store"


async def _asgi_get(
    app: FastAPI,
    path: str,
    raw_headers: list[tuple[bytes, bytes]],
    chunks: list[bytes] | None = None,
) -> tuple[int, dict[str, str], bytes, int]:
    reads = 0
    queue = list(chunks or [])
    status = 0
    resp_headers: dict[str, str] = {}
    body = bytearray()

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        if queue:
            return {
                "type": "http.request",
                "body": queue.pop(0),
                "more_body": bool(queue),
            }
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = int(message["status"])
            for k, v in message["headers"]:
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
    }
    await app(scope, receive, send)
    return status, resp_headers, bytes(body), reads


@pytest.mark.parametrize(
    "raw_length",
    [b"9" * 5000, b"0" * 5000, b"\xa00", b"0\xa0", b"\x0b0", b"5"],
)
def test_extreme_and_malformed_content_length_rejected_without_reading_stream(
    raw_length: bytes,
) -> None:
    case = _Harness()
    raw_headers = [
        (b"authorization", f"Bearer {GW_TOKEN}".encode("ascii")),
        (b"x-actor-telegram-user-id", str(ACTOR_ID).encode("ascii")),
        (b"content-length", raw_length),
    ]
    status, headers, body, reads = asyncio.run(
        _asgi_get(case.app, f"{ROUTE_PREFIX}/{LISTING_UUID}", raw_headers, [b"x"])
    )
    assert status == 400
    assert headers.get("cache-control") == "no-store"
    assert json.loads(body)["error"]["code"] == "VALIDATION_ERROR"
    assert reads == 0
    assert not case.store.calls and case.double.session_creations == 0


def test_declared_zero_content_length_with_nonempty_chunk_rejected_before_quota() -> (
    None
):
    case = _Harness()
    raw_headers = [
        (b"authorization", f"Bearer {GW_TOKEN}".encode("ascii")),
        (b"x-actor-telegram-user-id", str(ACTOR_ID).encode("ascii")),
        (b"content-length", b"0"),
    ]
    status, headers, body, reads = asyncio.run(
        _asgi_get(case.app, f"{ROUTE_PREFIX}/{LISTING_UUID}", raw_headers, [b"x"])
    )
    assert status == 400
    assert headers.get("cache-control") == "no-store"
    assert json.loads(body)["error"]["code"] == "VALIDATION_ERROR"
    assert reads >= 1
    assert not case.store.calls and case.double.session_creations == 0


def _valid_detail_payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "listing_id": str(LISTING_UUID),
        "title": "Camera",
        "description": "Lens kit",
        "rental_terms": "Deposit",
        "category": "PHOTO_VIDEO",
        "price": {"amount": "0.00", "currency": "RUB", "period_unit": "DAY"},
        "city_label": "Киров",
        "photo_positions": [0, 1],
        "contact_mode": "IN_BOT_ONLY",
        "created_at": "2026-01-01T12:00:00Z",
        "updated_at": "2026-01-01T13:00:00Z",
    }
    return base | overrides


@pytest.mark.parametrize(
    "bad_positions",
    [[1], [0, 0], [0, 2], [-1], list(range(11)), [True], [0, False]],
)
def test_detail_response_schema_rejects_invalid_photo_positions(
    bad_positions: list[object],
) -> None:
    with pytest.raises(ValidationError):
        DiscoveryDetailResponse.model_validate(
            _valid_detail_payload(photo_positions=bad_positions)
        )


@pytest.mark.parametrize("bad_mode", ["", "DIRECT_ONLY", "in_bot_only", "ANY"])
def test_detail_response_schema_rejects_unsupported_contact_modes(
    bad_mode: str,
) -> None:
    with pytest.raises(ValidationError):
        DiscoveryDetailResponse.model_validate(
            _valid_detail_payload(contact_mode=bad_mode)
        )


def test_detail_response_schema_accepts_valid_boundaries_and_rejects_bad_executor() -> (
    None
):
    for positions in ([], [0, 1], list(range(10))):
        for mode in ("IN_BOT_ONLY", "IN_BOT_AND_DIRECT"):
            parsed = DiscoveryDetailResponse.model_validate(
                _valid_detail_payload(photo_positions=positions, contact_mode=mode)
            )
            assert parsed.photo_positions == positions
            assert parsed.contact_mode == mode

    class _BadDetailExecutor:
        async def execute(
            self,
            *,
            actor: TrustedTelegramIdentity,
            listing_id: ListingId,
            claimed_telegram_user_id: int | None = None,
        ) -> ListingDetail | None:
            return ListingDetail(
                listing_id=listing_id,
                title="Camera",
                description="Lens kit",
                rental_terms="Deposit",
                category=ListingCategory.PHOTO_VIDEO,
                price=RentalPrice(Decimal("0.00"), Currency.RUB, RentalPeriodUnit.DAY),
                city_label="Киров",
                photo_positions=(0, 2),
                contact_mode=ListingContactMode.IN_BOT_ONLY,
                created_at=NOW,
                updated_at=NOW,
            )

    app = create_app(
        settings=_settings(),
        identity_service=IdentityService(
            _unused_uow, user_id_factory=lambda: USER_ID, clock=lambda: NOW
        ),
        uow_factory=_unused_uow,
        readiness_check=_ready,
        public_detail_service=_BadDetailExecutor(),
    )

    async def send() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.get(
                f"{ROUTE_PREFIX}/{LISTING_UUID}",
                headers={
                    "Authorization": f"Bearer {GW_TOKEN}",
                    "X-Actor-Telegram-User-Id": str(ACTOR_ID),
                },
            )

    resp = asyncio.run(send())
    assert resp.status_code == 500
    assert resp.headers.get("Cache-Control") == "no-store"
    assert resp.json()["error"]["code"] == "UNAVAILABLE"


@pytest.mark.parametrize(
    "raw_value", [None, 123, LISTING_UUID, b"550e8400-e29b-41d4-a716-446655440000"]
)
def test_parse_listing_id_rejects_non_string_inputs(raw_value: object) -> None:
    with pytest.raises(ListingValidationError):
        parse_listing_id(cast(str, raw_value))


@pytest.mark.parametrize(
    ("photo_count", "amount", "mode"),
    [
        (0, "0.00", ListingContactMode.IN_BOT_ONLY),
        (2, "125.50", ListingContactMode.IN_BOT_AND_DIRECT),
        (10, "9999999999999999.99", ListingContactMode.IN_BOT_ONLY),
    ],
)
def test_exact_eleven_field_public_detail_response(
    photo_count: int, amount: str, mode: ListingContactMode
) -> None:
    case = _Harness()
    photos = tuple(f"{SECRET_FILE_ID}-{i}" for i in range(photo_count))
    draft = replace(
        DRAFT,
        price=RentalPrice(Decimal(amount), Currency.RUB, RentalPeriodUnit.DAY),
        contact_preferences=ListingContactPreferences(
            mode, share_phone=mode is ListingContactMode.IN_BOT_AND_DIRECT
        ),
        photos=photos,
    )
    case.double.snapshot = DetailSnapshot(
        replace(LISTING, draft=draft), CITY, duplicate_city_name=True
    )

    resp = case.request(headers=case.headers(correlation_id="bad id with spaces!"))
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"
    assert UUID(resp.headers["X-Correlation-Id"])
    body = resp.json()
    assert body == {
        "listing_id": str(LISTING_UUID),
        "title": "Фотоаппарат Sony",
        "description": "Комплект с объективом",
        "rental_terms": "Возврат с аккумулятором",
        "category": "PHOTO_VIDEO",
        "price": {"amount": amount, "currency": "RUB", "period_unit": "DAY"},
        "city_label": "Киров, Кировская область",
        "photo_positions": list(range(photo_count)),
        "contact_mode": mode.value,
        "created_at": "2026-01-01T12:00:00Z",
        "updated_at": "2026-01-01T13:00:00Z",
    }
    assert len(body) == 11
    for excluded in (
        "photo_count",
        "photos",
        "file_id",
        "city_id",
        "owner_user_id",
        "distance_bucket_km",
        "private_latitude",
        "private_longitude",
        "share_phone",
    ):
        assert excluded not in body


def test_uniform_404_not_found_across_missing_and_ineligible_states() -> None:
    case = _Harness()
    trace = "fixed-trace-uniform-404"
    snapshots: list[DetailSnapshot | None] = [
        None,
        DetailSnapshot(ModerationListing(replace(DRAFT, location=None)), None, False),
        DetailSnapshot(
            ModerationListing(
                DRAFT,
                ListingStatus.PENDING_MODERATION,
                active_submission_id=SubmissionId(UUID(int=5)),
            ),
            CITY,
            True,
        ),
        DetailSnapshot(ModerationListing(DRAFT, ListingStatus.REJECTED), CITY, True),
        replace(CURRENT, listing=replace(LISTING, is_active=False)),
        replace(CURRENT, listing=replace(LISTING, is_restricted=True)),
        replace(CURRENT, listing=replace(LISTING, approved_content_version=1)),
        replace(CURRENT, listing=replace(LISTING, approved_content_version=None)),
    ]
    bodies: list[bytes] = []
    for index, snapshot in enumerate(snapshots, start=1):
        case.double.snapshot = snapshot
        resp = case.request(headers=case.headers(correlation_id=trace))
        assert resp.status_code == 404
        assert resp.headers.get("Cache-Control") == "no-store"
        assert resp.headers.get("X-Correlation-Id") == trace
        assert resp.json() == {
            "error": {
                "code": "NOT_FOUND",
                "message": "Not found",
                "correlation_id": trace,
            }
        }
        assert len(case.store.calls) == index
        bodies.append(resp.content)
    assert len(set(bodies)) == 1


def test_distinguishes_unregistered_legal_records_and_access_denials() -> None:
    case = _Harness()

    case.double.user = None
    unreg = case.request()
    assert unreg.status_code == 404
    assert unreg.headers.get("Cache-Control") == "no-store"
    assert unreg.json()["error"]["code"] == "UNREGISTERED"
    assert len(case.store.calls) == 1
    assert case.double.calls == ["identity"]

    for bad_user in (
        replace(USER, terms_acceptance=None),
        replace(USER, privacy_notice_acknowledgment=None),
        replace(USER, terms_acceptance=TermsOfServiceAcceptance("old", NOW)),
        replace(
            USER, privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment("old", NOW)
        ),
    ):
        case.double.calls.clear()
        case.double.user = bad_user
        prior = len(case.store.calls)
        legal = case.request()
        assert legal.status_code == 403
        assert legal.headers.get("Cache-Control") == "no-store"
        assert legal.json()["error"]["code"] == "LEGAL_RECORDS_REQUIRED"
        assert len(case.store.calls) == prior + 1
        assert case.double.calls == ["identity"]

    case.double.user = USER
    for denied_val in (False, None, 1):
        case.double.calls.clear()
        case.double.allowed = denied_val
        prior = len(case.store.calls)
        forbidden = case.request()
        assert forbidden.status_code == 403
        assert forbidden.headers.get("Cache-Control") == "no-store"
        assert forbidden.json()["error"]["code"] == "FORBIDDEN"
        assert len(case.store.calls) == prior + 1
        assert case.double.calls == ["identity", "access"]


def test_detail_rate_limit_outage_backend_and_unexpected_errors() -> None:
    case = _Harness()
    for _ in range(30):
        assert case.request().status_code == 200
    sessions_before = case.double.session_creations
    limited = case.request()
    assert limited.status_code == 429
    assert limited.headers.get("Cache-Control") == "no-store"
    assert limited.headers["Retry-After"] == "60"
    assert limited.json()["error"]["code"] == "RATE_LIMITED"
    assert case.double.session_creations == sessions_before

    case.now += timedelta(seconds=60)
    assert case.request().status_code == 200

    case.store.unavailable = True
    sessions_before = case.double.session_creations
    redis_err = case.request()
    assert redis_err.status_code == 503
    assert redis_err.headers.get("Cache-Control") == "no-store"
    assert redis_err.json()["error"]["code"] == "UNAVAILABLE"
    assert case.double.session_creations == sessions_before

    case.store.unavailable = False
    case.double.failure = "query"
    db_err = case.request()
    assert db_err.status_code == 503
    assert db_err.headers.get("Cache-Control") == "no-store"
    assert db_err.json()["error"]["code"] == "UNAVAILABLE"

    case.double.failure = None
    case.runner.boom = True
    internal = case.request()
    assert internal.status_code == 500
    assert internal.headers.get("Cache-Control") == "no-store"
    assert internal.json()["error"]["code"] == "UNAVAILABLE"
    assert internal.json()["error"]["message"] == "Internal service error"


def test_private_sentinels_excluded_from_all_responses_and_logs() -> None:
    case = _Harness()
    sentinels = (
        str(PRIVATE_LAT),
        str(PRIVATE_LON),
        SECRET_FILE_ID,
        SECRET_PHONE,
        SECRET_EMAIL,
        str(CITY_UUID),
        str(OWNER_ID.value),
        GW_TOKEN,
        NTF_TOKEN,
    )
    responses = [
        case.request(),
        case.request(listing_id="not-a-uuid"),
        case.request(headers=case.headers(token="wrong")),
    ]
    case.double.snapshot = None
    responses.append(case.request())
    case.double.snapshot = CURRENT
    case.double.failure = "query"
    responses.append(case.request())
    case.double.failure = None
    case.store.unavailable = True
    responses.append(case.request())
    case.store.unavailable = False
    case.runner.boom = True
    responses.append(case.request())

    for resp in responses:
        for secret in sentinels:
            assert secret not in resp.text
    logs = case.logs.getvalue()
    for secret in sentinels:
        assert secret not in logs
    assert "Traceback" not in logs
    assert f"route={ROUTE_PATTERN} status_code=200 caller=telegram_gateway" in logs
    assert f"route={ROUTE_PATTERN} status_code=503 caller=telegram_gateway" in logs
    assert f"route={ROUTE_PATTERN} status_code=500 caller=telegram_gateway" in logs


def test_independent_route_installation_and_runtime_composition_injection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    identity = IdentityService(
        _unused_uow, user_id_factory=lambda: USER_ID, clock=lambda: NOW
    )
    store = STORE(lambda: NOW)
    double = _LazyDetailDouble()
    detail_runner = _DetailRunner(
        PublicListingDetail(
            identities=double,
            access=double,
            listings=double,
            limits=PreventiveRateLimitService(store),
            required_versions=VERSIONS,
        ),
        double,
    )

    detail_only = create_app(
        settings=settings,
        identity_service=identity,
        uow_factory=_unused_uow,
        readiness_check=_ready,
        public_detail_service=detail_runner,
    )
    detail_paths = {r.path for r in detail_only.routes if isinstance(r, APIRoute)}
    assert ROUTE_PATTERN in detail_paths
    assert SEARCH_ROUTE not in detail_paths

    search_only = create_app(
        settings=settings,
        identity_service=identity,
        uow_factory=_unused_uow,
        readiness_check=_ready,
        public_search_service=cast(PublicSearchExecutor, object()),
    )
    search_paths = {r.path for r in search_only.routes if isinstance(r, APIRoute)}
    assert SEARCH_ROUTE in search_paths
    assert ROUTE_PATTERN not in search_paths

    wired_details: list[PublicDetailExecutor | None] = []
    real_install = http_app.install_discovery_routes

    def spy_install(
        app: FastAPI,
        service: PublicSearchExecutor | None,
        *,
        detail_service: PublicDetailExecutor | None = None,
    ) -> None:
        wired_details.append(detail_service)
        real_install(app, service, detail_service=detail_service)

    class _FakeRedis:
        def register_script(self, _script: str) -> object:
            return object()

    class _CustomAccess:
        async def may_view_detail(self, user_id: UserId, listing_id: ListingId) -> bool:
            return False

    custom_access = _CustomAccess()
    monkeypatch.setattr(http_app, "install_discovery_routes", spy_install)
    monkeypatch.setattr(http_app, "create_session_factory", lambda _eng: lambda: None)

    composed = http_app._compose_runtime_app(
        settings,
        cast(AsyncEngine, object()),
        cast(Redis, _FakeRedis()),
        detail_access=custom_access,
    )
    composed_paths = {r.path for r in composed.routes if isinstance(r, APIRoute)}
    assert ROUTE_PATTERN in composed_paths
    assert SEARCH_ROUTE in composed_paths
    assert len(wired_details) == 1
    wired = wired_details[0]
    assert isinstance(wired, PostgresPublicDetailRunner)
    assert wired._access is custom_access
    assert wired._versions == VERSIONS
